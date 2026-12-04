#!/usr/bin/env python3
"""Build-time policy for the pinned FreeRADIUS PostgreSQL accounting queries.

Keep upstream INSERT values and unrelated config. Replace active Start,
Interim-Update and Stop paths and guard NAS Accounting-On/Off bulk closure,
rejecting unexpected upstream layouts.
"""
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

STAGES = {"start": 2, "interim-update": 2, "stop": 3}
INSERT = "INSERT INTO ${....acct_table1}"
CONFLICT = "ON CONFLICT (AcctUniqueId)"
CONT = " \\" + "\n\t\t\t\t"
NETWORK_FIELDS = ("framedipaddress", "framedipv6address", "framedipv6prefix",
                  "framedinterfaceid", "delegatedipv6prefix")


def replace_stage(match, stage):
    section = match.group(0)
    queries = re.findall(r'^\t\t\tquery = "([\s\S]*?)"\n', section, re.M)
    disabled = re.findall(r'^\t\t\t-query = "', section, re.M)
    inserts = [q for q in queries if INSERT in q]
    if (len(queries) != STAGES[stage] or len(disabled) != 1 or len(inserts) != 1
            or inserts[0].count(CONFLICT) != 1 or inserts[0].count(INSERT) != 1):
        raise ValueError("Unexpected upstream accounting layout: " + stage)
    prefix, old_tail = inserts[0].split(CONFLICT)
    if stage == "start":
        if "DO UPDATE" not in old_tail or "AcctStartTime =" not in old_tail:
            raise ValueError("Unexpected upstream Start conflict rule")
    elif not old_tail.strip().endswith("DO NOTHING"):
        raise ValueError("Unexpected upstream conflict rule: " + stage)
    # Aliased target and EXCLUDED refer to the existing locked row and incoming
    # cumulative values. PostgreSQL rechecks the predicate under the row lock.
    prefix = prefix.replace(INSERT, INSERT + " AS prior")
    # Native Class keys omit User-Name and NAS address. Keep the existing
    # key and refuse mutation of a row with a different stored scope.
    # The reported NAS address is not an authenticated device identity.
    scope = ["prior.username IS NOT DISTINCT FROM EXCLUDED.username",
             "prior.nasipaddress IS NOT DISTINCT FROM EXCLUDED.nasipaddress",
             "prior.acctsessionid IS NOT DISTINCT FROM EXCLUDED.acctsessionid"]
    if stage == "start":
        # A duplicate or delayed Start never resets an established snapshot.
        clauses = ["DO UPDATE SET acctuniqueid = prior.acctuniqueid",
                   "WHERE " + scope[0]] + ["AND " + x for x in scope[1:]]
    else:
        duration = ("COALESCE(EXCLUDED.acctsessiontime, prior.acctsessiontime, 0)"
                    if stage == "interim-update" else
                    "COALESCE(EXCLUDED.acctsessiontime, EXTRACT(EPOCH FROM "
                    "(EXCLUDED.acctupdatetime - prior.acctstarttime))::bigint)")
        assignments = ["acctupdatetime = EXCLUDED.acctupdatetime",
                       "acctsessiontime = " + duration,
                       "acctinputoctets = EXCLUDED.acctinputoctets",
                       "acctoutputoctets = EXCLUDED.acctoutputoctets"]
        assignments += [f"{f} = EXCLUDED.{f}" for f in NETWORK_FIELDS]
        if stage == "interim-update":
            assignments += ["acctinterval = CASE WHEN EXCLUDED.acctupdatetime > prior.acctupdatetime "
                            "THEN EXTRACT(EPOCH FROM (EXCLUDED.acctupdatetime - "
                            "COALESCE(prior.acctupdatetime, prior.acctstarttime)))::bigint "
                            "ELSE prior.acctinterval END"]
        else:
            assignments += ["acctstoptime = EXCLUDED.acctstoptime",
                            "acctterminatecause = EXCLUDED.acctterminatecause",
                            "connectinfo_stop = '%{Connect-Info}'"]
        clauses = ["DO UPDATE SET " + ("," + CONT).join(assignments),
                   "WHERE prior.acctstoptime IS NULL",
                   *("AND " + x for x in scope),
                   "AND EXCLUDED.acctupdatetime >= COALESCE(prior.acctupdatetime, prior.acctstarttime)",
                   "AND EXCLUDED.acctupdatetime >= prior.acctstarttime",
                   "AND EXCLUDED.acctinputoctets >= GREATEST(COALESCE(prior.acctinputoctets, 0), 0)",
                   "AND EXCLUDED.acctoutputoctets >= GREATEST(COALESCE(prior.acctoutputoctets, 0), 0)",
                   "AND " + duration + " >= GREATEST(COALESCE(prior.acctsessiontime, 0), 0)"]
    query = prefix + CONFLICT + CONT + CONT.join(clauses)
    # SQL accounting tries the next query when an upsert affects zero rows.
    # ACK a guarded conflict only if that exact session still exists. A
    # no-op update preserves every logical value; it still writes a tuple.
    # Mirror the pinned INSERT expressions exactly (Stop has no IPv4
    # zero default). Never acknowledge a foreign stored scope via fallback.
    nas = ("%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}" if stage == "stop"
           else "%{%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}:-0.0.0.0}")
    fallback = ('\\\n\t\t\t\tUPDATE ${....acct_table1} SET acctuniqueid = acctuniqueid'
                + CONT + "WHERE acctuniqueid = '%{Acct-Unique-Session-Id}'"
                + CONT + "AND username IS NOT DISTINCT FROM '%{SQL-User-Name}'"
                + CONT + "AND nasipaddress IS NOT DISTINCT FROM '" + nas + "'::inet"
                + CONT + "AND acctsessionid IS NOT DISTINCT FROM '%{Acct-Session-Id}'")
    result = '\t\t' + stage + ' {\n\t\t\tquery = "' + query + '"\n'
    if stage != "start":
        result += '\t\t\tquery = "' + fallback + '"\n'
    return result + '\t\t}\n'


def guard_nas_reload(source):
    # Accounting-Off references the same active Accounting-On query.
    pattern = r'(?ms)^\t\taccounting-on \{\n.*?^\t\t\}\n'
    matches = list(re.finditer(pattern, source))
    off = r'(?m)^\t\taccounting-off \{\n\t\t\tquery = "\$\{\.\.accounting-on\.query\}"\n\t\t\}\n'
    if len(matches) != 1 or len(re.findall(off, source)) != 1:
        raise ValueError("Unexpected NAS accounting reload layout")
    section = matches[0].group(0)
    queries = re.findall(r'^\t\t\tquery = "([\s\S]*?)"\n', section, re.M)
    if len(queries) != 1 or len(re.findall(r'^\t\t\t-query = "', section, re.M)) != 1:
        raise ValueError("Unexpected NAS accounting reload query count")
    query = queries[0]
    anchor = "AND AcctStartTime <= ${....event_timestamp}"
    scope = "AND NASIPAddress= '%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}'"
    duration = "(${....event_timestamp_epoch} - EXTRACT(EPOCH FROM(AcctStartTime)))"
    if (query.count(anchor) != 1 or query.count(scope) != 1
            or query.count("WHERE AcctStopTime IS NULL") != 1
            or query.count("AcctSessionTime = " + duration) != 1
            or not query.endswith(anchor)):
        raise ValueError("Unexpected NAS accounting reload SQL")
    # A delayed reboot/off event must not close a session with a newer
    # observed update, nor reduce its reported cumulative duration.
    # Do not synthesize an ACK when no eligible rows are affected.
    guard = (CONT + "AND ${....event_timestamp} >= COALESCE(AcctUpdateTime, AcctStartTime)"
             + CONT + "AND " + duration + " >= GREATEST(COALESCE(AcctSessionTime, 0), 0)")
    changed = section.replace(query, query + guard, 1)
    return source[:matches[0].start()] + changed + source[matches[0].end():]


def transform(source):
    source = guard_nas_reload(source)
    for stage in STAGES:
        pattern = r'(?ms)^\t\t' + re.escape(stage) + r' \{\n.*?^\t\t\}\n'
        source, count = re.subn(pattern, lambda m: replace_stage(m, stage), source)
        if count != 1:
            raise ValueError("Missing or duplicate stage: " + stage)
    return source


def transform_class_identity(source):
    # Pinned upstream xlat_fmt_to_ref trims leading whitespace and treats
    # a leading ampersand as an attribute reference. An expanded Class
    # payload starting with '&' is data, not an attribute name. Preserve
    # the exact legacy expression for every ordinary token; repair only
    # the ambiguous literal path. Tmp-String-9 is already owned and cleared
    # by acct_unique. Do not rewrite existing stored identities.
    old = ('\t\tupdate request {\n'
           '\t\t\t&Acct-Unique-Session-Id := "%{md5:%{string:&Tmp-Octets-9},%{Acct-Session-ID}}"\n'
           '\t\t}\n')
    # The pinned policy must still initialize and clear its temporary value.
    if (source.count(old) != 1
            or source.count('&Tmp-Octets-9 = "0x%{1}"') != 1
            or source.count("&Tmp-String-9 !* ANY") != 2
            or source.count('acct_unique {') != 1):
        raise ValueError("Unexpected native Class identity layout")
    replacement = (
        '\t\tif ("%{string:&Tmp-Octets-9}" =~ /^[[:space:]]*&/) {\n'
        '\t\t\tupdate request {\n'
        '\t\t\t\t&Tmp-String-9 := "%{string:&Tmp-Octets-9},%{Acct-Session-ID}"\n'
        '\t\t\t}\n'
        '\t\t\tupdate request {\n'
        '\t\t\t\t&Acct-Unique-Session-Id := "%{md5:&Tmp-String-9}"\n'
        '\t\t\t}\n'
        '\t\t}\n'
        '\t\telse {\n' + ''.join('\t' + line for line in old.splitlines(keepends=True))
        + '\t\t}\n')
    return source.replace(old, replacement, 1)


def apply(path, transformer=transform):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected regular native query file")
    result = transformer(path.read_text(encoding="utf-8"))
    fd, tmp = tempfile.mkstemp(prefix=".acct-policy-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(result)
        os.chmod(tmp, stat.S_IMODE(info.st_mode))
        os.chown(tmp, info.st_uid, info.st_gid)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


if __name__ == "__main__":
    apply(Path(sys.argv[1]))
    print("Monotonic PostgreSQL accounting query policy applied")
    if len(sys.argv) == 3:
        apply(Path(sys.argv[2]), transform_class_identity)
        print("Class literal identity compatibility guard applied")
