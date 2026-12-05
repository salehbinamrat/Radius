using Npgsql;

namespace RadiusManager.Api;

/// <summary>
/// Read-only, lab-only accounting inspection. A radacct row is a cumulative
/// per-session snapshot; its counters must not be treated as per-packet deltas.
/// This is NOT a balance ledger, and it does NOT enforce quotas.
/// </summary>
public static class LabUsageEndpoints
{
    public static IEndpointRouteBuilder MapLabUsageEndpoints(this IEndpointRouteBuilder app)
    {
        var api = app.MapGroup("/api/lab-accounts").RequireRateLimiting("admin");
        api.MapGet("/{username}/usage", async (string username, NpgsqlDataSource db, CancellationToken ct) =>
        {
            if (!LabAccountRules.IsLabUsername(username))
                return Results.BadRequest(new { error = "رقم الكرت التجريبي غير صالح" });

            // One statement, one PostgreSQL MVCC snapshot. Read the registered
            // account's accounting rows once and reuse the projection for totals
            // and duplicate candidates. Keep the shared anomaly classifier.
            const string sql = """
                SELECT s.upload_bytes, s.download_bytes, s.session_count,
                       s.open_sessions, s.stale_sessions, s.anomalous_sessions,
                       s.observed_nas_count, s.latest_accounting_at,
                       s.duplicate_candidate_groups, s.overlap_candidate_identities
                FROM public.app_lab_accounts l
                CROSS JOIN LATERAL (
                    WITH rows AS MATERIALIZED (
                        SELECT a.acctinputoctets, a.acctoutputoctets,
                               a.acctstarttime, a.acctupdatetime, a.acctstoptime,
                               a.nasipaddress, a.acctsessionid,
                               public.app_accounting_row_anomalous(a) AS anomalous
                        FROM public.radacct a
                        WHERE a.username=l.username
                    ), totals AS (
                        SELECT COALESCE(SUM(GREATEST(COALESCE(acctinputoctets,0),0)::numeric),0) AS upload_bytes,
                               COALESCE(SUM(GREATEST(COALESCE(acctoutputoctets,0),0)::numeric),0) AS download_bytes,
                               COUNT(*)::bigint AS session_count,
                               COUNT(*) FILTER (WHERE acctstoptime IS NULL)::bigint AS open_sessions,
                               COUNT(*) FILTER (WHERE acctstoptime IS NULL
                                   AND COALESCE(acctupdatetime,acctstarttime) < now()-interval '10 minutes')::bigint AS stale_sessions,
                               COUNT(*) FILTER (WHERE anomalous)::bigint AS anomalous_sessions,
                               COUNT(DISTINCT nasipaddress)::bigint AS observed_nas_count,
                               MAX(COALESCE(acctstoptime,acctupdatetime,acctstarttime))::timestamptz AS latest_accounting_at
                        FROM rows
                    ), duplicates AS (
                        SELECT COUNT(*)::bigint AS duplicate_candidate_groups
                        FROM (
                            SELECT nasipaddress,acctsessionid,acctstarttime
                            FROM rows
                            WHERE nasipaddress IS NOT NULL
                              AND acctsessionid IS NOT NULL AND acctsessionid <> ''
                              AND acctstarttime IS NOT NULL
                            GROUP BY nasipaddress,acctsessionid,acctstarttime
                            HAVING COUNT(*) > 1
                        ) groups
                    ), closed_intervals AS (
                        SELECT nasipaddress,acctsessionid,acctstarttime,
                               MAX(acctstoptime) AS stopped_at
                        FROM rows
                        WHERE nasipaddress IS NOT NULL
                          AND acctsessionid IS NOT NULL AND acctsessionid <> ''
                          AND acctstarttime IS NOT NULL
                          AND acctstoptime > acctstarttime
                        GROUP BY nasipaddress,acctsessionid,acctstarttime
                    ), ordered_intervals AS (
                        SELECT nasipaddress,acctsessionid,acctstarttime,
                               MAX(stopped_at) OVER (
                                   PARTITION BY nasipaddress,acctsessionid
                                   ORDER BY acctstarttime
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                               ) AS prior_end
                        FROM closed_intervals
                    ), overlap_summary AS (
                        SELECT COUNT(*)::bigint AS overlap_candidate_identities
                        FROM (
                            SELECT nasipaddress,acctsessionid
                            FROM ordered_intervals
                            WHERE prior_end > acctstarttime
                            GROUP BY nasipaddress,acctsessionid
                        ) candidates
                    )
                    SELECT totals.*,duplicates.duplicate_candidate_groups,overlap_summary.overlap_candidate_identities
                    FROM totals CROSS JOIN duplicates CROSS JOIN overlap_summary
                ) s
                WHERE l.username=@name
                """;
            await using var cmd = db.CreateCommand(sql);
            cmd.Parameters.AddWithValue("name", username);
            await using var reader = await cmd.ExecuteReaderAsync(ct);
            if (!await reader.ReadAsync(ct))
                return Results.NotFound(new { error = "الكرت التجريبي غير موجود" });
            if (reader.IsDBNull(2))
                return Results.Problem("Accounting snapshot unavailable", statusCode: 503);

            var report = new LabUsageReport(
                Username: username,
                UploadBytes: reader.GetDecimal(0),
                DownloadBytes: reader.GetDecimal(1),
                Sessions: reader.GetInt64(2),
                OpenSessions: reader.GetInt64(3),
                StaleSessions: reader.GetInt64(4),
                AnomalousSessions: reader.GetInt64(5),
                ObservedNas: reader.GetInt64(6),
                LatestAccountingAt: reader.IsDBNull(7) ? null : reader.GetDateTime(7),
                DuplicateCandidateGroups: reader.GetInt64(8),
                OverlapCandidateIdentities: reader.GetInt64(9));
            return Results.Ok(new
            {
                report.Username, report.UploadBytes, report.DownloadBytes,
                TotalBytes = report.TotalBytes, report.Sessions, report.OpenSessions,
                report.StaleSessions, report.AnomalousSessions, report.ObservedNas,
                report.LatestAccountingAt, report.DuplicateCandidateGroups, report.OverlapCandidateIdentities,
                ReportIsFinal = report.IsClosedAndUnanomalous,
                BillingVerified = false,
                QuotaEnforced = false,
                Warning = report.DuplicateCandidateGroups > 0
                    ? "توجد مجموعات سجلات يحتمل تكرارها. الإجمالي الخام قد يتضمن احتسابا مزدوجا؛ يلزم التحقق والمصالحة قبل أي اعتماد مالي."
                    : report.OverlapCandidateIdentities > 0
                        ? "توجد هويات جلسات مغلقة متداخلة بأوقات بدء مختلفة؛ الإجمالي الخام غير معتمد للرصيد. التداخل دليل للمراجعة وليس إثباتا لهوية واحدة."
                        : "سجل استهلاك تجريبي فقط. الرسائل المفقودة أو المتأخرة قد تغير النتيجة، ولا يجوز استخدامه لخصم رصيد كرت فعلي."
            });
        });
        api.MapLabReconciliationEndpoints();
        return app;
    }
}

public sealed record LabUsageReport(
    string Username,
    decimal UploadBytes,
    decimal DownloadBytes,
    long Sessions,
    long OpenSessions,
    long StaleSessions,
    long AnomalousSessions,
    long ObservedNas,
    DateTime? LatestAccountingAt,
    long DuplicateCandidateGroups,
    long OverlapCandidateIdentities)
{
    public decimal TotalBytes => checked(UploadBytes + DownloadBytes);
    public bool IsClosedAndUnanomalous =>
        Sessions > 0 && OpenSessions == 0 && StaleSessions == 0 && AnomalousSessions == 0
        && DuplicateCandidateGroups == 0 && OverlapCandidateIdentities == 0;
}
