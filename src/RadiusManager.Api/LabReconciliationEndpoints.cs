using Npgsql;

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
            const string sql = """
                SELECT g.nas_ip, g.session_id, g.started_at, g.row_count,
                       g.open_rows, g.anomalous_rows, g.raw_upload, g.raw_download,
                       g.identical_closed
                FROM public.app_lab_accounts l
                LEFT JOIN LATERAL (
                    SELECT a.nasipaddress::text AS nas_ip, a.acctsessionid AS session_id,
                           a.acctstarttime AS started_at, COUNT(*) AS row_count,
                           COUNT(*) FILTER (WHERE a.acctstoptime IS NULL) AS open_rows,
                           COUNT(*) FILTER (WHERE public.app_accounting_row_anomalous(a)) AS anomalous_rows,
                           SUM(GREATEST(COALESCE(a.acctinputoctets,0),0)::numeric) AS raw_upload,
                           SUM(GREATEST(COALESCE(a.acctoutputoctets,0),0)::numeric) AS raw_download,
                           (BOOL_AND(a.acctstoptime IS NOT NULL
                              AND a.acctupdatetime IS NOT NULL
                              AND a.acctsessiontime IS NOT NULL AND a.acctsessiontime >= 0
                              AND NOT public.app_accounting_row_anomalous(a))
                            AND COUNT(DISTINCT (a.acctupdatetime,a.acctstoptime,
                                a.acctsessiontime,a.acctinputoctets,a.acctoutputoctets)) = 1) AS identical_closed
                    FROM public.radacct a
                    WHERE a.username=l.username
                      AND a.nasipaddress IS NOT NULL AND a.acctsessionid IS NOT NULL
                      AND a.acctsessionid <> '' AND a.acctstarttime IS NOT NULL
                    GROUP BY a.nasipaddress,a.acctsessionid,a.acctstarttime
                    HAVING COUNT(*) > 1
                    ORDER BY a.acctstarttime DESC, a.nasipaddress::text COLLATE "C", a.acctsessionid COLLATE "C"
                    LIMIT 101
                ) g ON true
                WHERE l.username=@name
                ORDER BY g.started_at DESC, g.nas_ip COLLATE "C", g.session_id COLLATE "C"
                """;
            await using var cmd = db.CreateCommand(sql);
            cmd.Parameters.AddWithValue("name", username);
            await using var reader = await cmd.ExecuteReaderAsync(ct);
            if (!await reader.ReadAsync(ct))
                return Results.NotFound(new { error = "الكرت التجريبي غير موجود" });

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
                username, groups, hasMore, limit = PageLimit,
                labOnly = true,
                reconciliationApplied = false,
                billingVerified = false,
                quotaEnforced = false,
                warning = "مجموعات مرشحة للمراجعة فقط؛ حتى تطابق اللقطات لا يثبت أنها جلسة واحدة. لا يتم دمج السجلات أو خصم الرصيد."
            });
        });
    }
}
