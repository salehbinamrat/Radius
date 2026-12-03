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

            // One statement, one PostgreSQL MVCC snapshot. The existing STABLE
            // aggregate must be evaluated only for a registered lab account.
            // LEFT JOIN distinguishes a missing account from an unavailable report.
            const string sql = """
                SELECT s.upload_bytes, s.download_bytes, s.session_count,
                       s.open_sessions, s.stale_sessions, s.anomalous_sessions,
                       s.observed_nas_count, s.latest_accounting_at,
                       d.duplicate_candidate_groups
                FROM public.app_lab_accounts l
                LEFT JOIN LATERAL public.app_lab_usage_snapshot(l.username) s ON true
                CROSS JOIN LATERAL (
                    SELECT count(*)::bigint AS duplicate_candidate_groups
                    FROM (
                        SELECT a.nasipaddress, a.acctsessionid, a.acctstarttime
                        FROM public.radacct a
                        WHERE a.username=l.username
                          AND a.nasipaddress IS NOT NULL
                          AND a.acctsessionid IS NOT NULL AND a.acctsessionid <> ''
                          AND a.acctstarttime IS NOT NULL
                        GROUP BY a.nasipaddress, a.acctsessionid, a.acctstarttime
                        HAVING count(*) > 1
                    ) candidates
                ) d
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
                DuplicateCandidateGroups: reader.GetInt64(8));
            return Results.Ok(new
            {
                report.Username, report.UploadBytes, report.DownloadBytes,
                TotalBytes = report.TotalBytes, report.Sessions, report.OpenSessions,
                report.StaleSessions, report.AnomalousSessions, report.ObservedNas,
                report.LatestAccountingAt, report.DuplicateCandidateGroups,
                ReportIsFinal = report.IsClosedAndUnanomalous,
                BillingVerified = false,
                QuotaEnforced = false,
                Warning = report.DuplicateCandidateGroups > 0
                    ? "توجد مجموعات سجلات يحتمل تكرارها. الإجمالي الخام قد يتضمن احتسابا مزدوجا؛ يلزم التحقق والمصالحة قبل أي اعتماد مالي."
                    : "سجل استهلاك تجريبي فقط. الرسائل المفقودة أو المتأخرة قد تغير النتيجة، ولا يجوز استخدامه لخصم رصيد كرت فعلي."
            });
        });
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
    long DuplicateCandidateGroups)
{
    public decimal TotalBytes => checked(UploadBytes + DownloadBytes);
    public bool IsClosedAndUnanomalous =>
        Sessions > 0 && OpenSessions == 0 && StaleSessions == 0 && AnomalousSessions == 0
        && DuplicateCandidateGroups == 0;
}
