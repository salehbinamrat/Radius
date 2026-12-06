using Npgsql;
using System.Text.Json;

namespace RadiusManager.Api;

/// <summary>Bounded, read-only evidence for human review, never a deduplicator.</summary>
public static class LabReconciliationEndpoints
{
    public const int PageLimit = 100;
    public static void MapLabReconciliationEndpoints(this RouteGroupBuilder api)
    {
        api.MapGet("/{username}/reconciliation", async (string username, NpgsqlDataSource db, CancellationToken ct) =>
        {
            if (!LabAccountRules.IsLabUsername(username))
                return Results.BadRequest(new { error = "رقم الكرت التجريبي غير صالح" });

            // Registered-account scope and groups in a single MVCC statement.
            // Exact start time is only a candidate grouping, not logical identity.
            // A02.04A benchmark: share one grouped scan for both independent lists.
            const string sql = """
                SELECT result.*
                FROM public.app_lab_accounts l
                CROSS JOIN LATERAL (
                    WITH grouped AS MATERIALIZED (
                        SELECT a.nasipaddress,a.acctsessionid,a.acctstarttime,
                            COUNT(*) AS row_count,
                            COUNT(*) FILTER (WHERE a.acctstoptime IS NULL) AS open_rows,
                            COUNT(*) FILTER (WHERE public.app_accounting_row_anomalous(a)) AS anomalous_rows,
                            SUM(GREATEST(COALESCE(a.acctinputoctets,0),0)::numeric) AS raw_upload,
                            SUM(GREATEST(COALESCE(a.acctoutputoctets,0),0)::numeric) AS raw_download,
                            (BOOL_AND(a.acctstoptime IS NOT NULL
                                AND a.acctupdatetime IS NOT NULL
                                AND a.acctsessiontime IS NOT NULL AND a.acctsessiontime >= 0
                                AND NOT public.app_accounting_row_anomalous(a))
                                AND COUNT(DISTINCT (a.acctupdatetime,a.acctstoptime,
                                    a.acctsessiontime,a.acctinputoctets,a.acctoutputoctets)) = 1) AS identical_closed,
                            MAX(a.acctstoptime) FILTER (WHERE a.acctstoptime > a.acctstarttime) AS stopped_at
                        FROM public.radacct a
                        WHERE a.username=l.username
                          AND a.nasipaddress IS NOT NULL AND a.acctsessionid IS NOT NULL
                          AND a.acctsessionid <> '' AND a.acctstarttime IS NOT NULL
                        GROUP BY a.nasipaddress,a.acctsessionid,a.acctstarttime
                    )
                    SELECT g.nas_ip,g.session_id,g.started_at,g.row_count,
                           g.open_rows,g.anomalous_rows,g.raw_upload,g.raw_download,
                           g.identical_closed,evidence.items
                    FROM (SELECT 1) seed
                    LEFT JOIN LATERAL (
                        SELECT nasipaddress::text AS nas_ip,acctsessionid AS session_id,
                            acctstarttime AS started_at,row_count,open_rows,anomalous_rows,
                            raw_upload,raw_download,identical_closed
                        FROM grouped
                        WHERE row_count > 1
                        ORDER BY acctstarttime DESC,nasipaddress::text COLLATE "C",acctsessionid COLLATE "C"
                        LIMIT 101
                    ) g ON true
                    CROSS JOIN LATERAL (
                        WITH closed_intervals AS (
                            SELECT nasipaddress,acctsessionid,acctstarttime,stopped_at
                            FROM grouped WHERE stopped_at IS NOT NULL
                        ), ordered_intervals AS (
                                SELECT nasipaddress,acctsessionid,acctstarttime,
                                       MAX(stopped_at) OVER (
                                           PARTITION BY nasipaddress,acctsessionid
                                           ORDER BY acctstarttime
                                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                                       ) AS prior_end
                                FROM closed_intervals
                            ), witnesses AS (
                                SELECT DISTINCT ON (nasipaddress,acctsessionid)
                                       nasipaddress,acctsessionid,acctstarttime,prior_end
                                FROM ordered_intervals
                                WHERE prior_end > acctstarttime
                                ORDER BY nasipaddress,acctsessionid,acctstarttime
                            ), bounded AS (
                                SELECT nasipaddress::text AS nas_ip,acctsessionid AS session_id,
                                       acctstarttime AS later_start,prior_end
                                FROM witnesses
                                ORDER BY acctstarttime DESC,nasipaddress::text COLLATE "C",acctsessionid COLLATE "C"
                                LIMIT 101
                            )
                            SELECT COALESCE(jsonb_agg(jsonb_build_object(
                                'nasIp',nas_ip,'sessionId',session_id,
                                'laterStartedAt',later_start,'priorEndAt',prior_end)
                                ORDER BY later_start DESC,nas_ip COLLATE "C",session_id COLLATE "C"),'[]'::jsonb)::text AS items
                            FROM bounded
        
                    ) evidence
                ) result
                WHERE l.username=@name
                ORDER BY result.started_at DESC,result.nas_ip COLLATE "C",result.session_id COLLATE "C"
                """;
            await using var cmd = db.CreateCommand(sql);
            cmd.Parameters.AddWithValue("name", username);
            await using var reader = await cmd.ExecuteReaderAsync(ct);
            if (!await reader.ReadAsync(ct))
                return Results.NotFound(new { error = "الكرت التجريبي غير موجود" });

            // A bounded witness per identity, not all intervals. Both
            // evidence lists use one MVCC statement; usage remains separate.
            using var overlapDocument = JsonDocument.Parse(reader.GetString(9));
            var overlapHasMore = overlapDocument.RootElement.GetArrayLength() > PageLimit;
            var overlapIdentities = overlapDocument.RootElement.EnumerateArray()
                .Take(PageLimit).Select(item => item.Clone()).ToArray();
            var groups = new List<object>();
            var hasMore = false;
            do
            {
                if (reader.IsDBNull(3)) break; // Known account with no candidates.
                if (groups.Count == PageLimit) { hasMore = true; break; }
                groups.Add(new
                {
                    nasIp = reader.GetString(0),
                    sessionId = reader.GetString(1),
                    startedAt = reader.GetDateTime(2),
                    rows = reader.GetInt64(3),
                    openRows = reader.GetInt64(4),
                    anomalousRows = reader.GetInt64(5),
                    rawUploadBytes = reader.GetDecimal(6),
                    rawDownloadBytes = reader.GetDecimal(7),
                    evidence = reader.GetBoolean(8) ? "identical-closed-snapshots" : "mixed-or-incomplete-snapshots"
                });
            } while (await reader.ReadAsync(ct));
            return Results.Ok(new
            {
                username, groups, hasMore, overlapIdentities, overlapHasMore, limit = PageLimit,
                labOnly = true,
                reconciliationApplied = false,
                billingVerified = false,
                quotaEnforced = false,
                warning = "مجموعات مرشحة للمراجعة فقط؛ حتى تطابق اللقطات لا يثبت أنها جلسة واحدة. لا يتم دمج السجلات أو خصم الرصيد."
            });
        });
    }
}
