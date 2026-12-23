param(
    [int]$Port = 8787
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.Web.Extensions

$RootDir = "D:\SNAPMINT"
$WebDir = Join-Path $RootDir "web"
$DataDir = Join-Path $RootDir "data"
$EnvPath = Join-Path $RootDir ".env"
$CatalogPath = Join-Path $DataDir "emis_catalog.json"
$ImgCachePath = Join-Path $DataDir "images_cache.json"
$ScratchDir = Join-Path $env:TEMP "wexpo_dashboard_tmp"
New-Item -ItemType Directory -Path $DataDir, $ScratchDir -Force | Out-Null

# Locate live DB (prefer Debian Z:\ live DB, fallback to local D:\SNAPMINT\snapmint_buybox.db)
function Get-DbPath {
    $remote = "Z:\Desktop\snapmint-tracker\snapmint_buybox.db"
    if (Test-Path $remote) { return $remote }
    return (Join-Path $RootDir "snapmint_buybox.db")
}

function Read-EnvMap {
    $map = @{}
    if (Test-Path $EnvPath) {
        foreach ($line in (Get-Content $EnvPath)) {
            if ($line -match '^\s*([^#=]+)=(.*)$') {
                $map[$matches[1].Trim()] = $matches[2].Trim()
            }
        }
    }
    return $map
}

function Parse-Bool($val, $default = $true) {
    if ($null -eq $val -or $val -eq "") { return $default }
    return @("1","true","yes","on") -contains $val.ToString().Trim().ToLower()
}

function Parse-IntList($val) {
    $out = @()
    if (-not $val) { return $out }
    foreach ($p in ($val -split ',')) {
        $s = $p.Trim()
        if ($s -match '^-?\d+$') { $out += [int64]$s }
    }
    return $out
}

function Norm-Url($u) {
    if (-not $u) { return "" }
    return $u.ToString().Trim().Split('?')[0].Split('#')[0].TrimEnd('/')
}

function Norm-Sku($s) {
    if (-not $s) { return "" }
    return ([regex]::Replace($s.ToString().Replace([char]0x00A0, ' '), '\s+', ' ')).Trim().ToUpper()
}

function Clean-HtmlText($h) {
    if (-not $h) { return "" }
    $t = [regex]::Replace($h, '<[^>]+>', ' ')
    $t = [System.Net.WebUtility]::HtmlDecode($t)
    $t = $t.Replace([char]0x00A0, ' ')
    return ([regex]::Replace($t, '\s+', ' ')).Trim()
}

function Now-Ist {
    $ist = [TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
    return [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $ist).ToString("dd-MMM-yyyy hh:mm tt 'IST'")
}

# Compile winsqlite3 P/Invoke helper once
$sqlCode = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class DashSql {
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall, CharSet = CharSet.Ansi)]
    public static extern int sqlite3_open_v2(string filename, out IntPtr db, int flags, IntPtr zVfs);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_close(IntPtr db);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_prepare_v2(IntPtr db, byte[] zSqlUtf8, int nByte, out IntPtr ppStmt, IntPtr pzTail);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_bind_text(IntPtr stmt, int idx, byte[] valUtf8, int nBytes, IntPtr destructor);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_bind_int64(IntPtr stmt, int idx, long val);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_bind_double(IntPtr stmt, int idx, double val);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_bind_null(IntPtr stmt, int idx);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_step(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_finalize(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_column_count(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_column_type(IntPtr stmt, int iCol);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern IntPtr sqlite3_column_name(IntPtr stmt, int iCol);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern IntPtr sqlite3_column_text(IntPtr stmt, int iCol);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern long sqlite3_column_int64(IntPtr stmt, int iCol);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern double sqlite3_column_double(IntPtr stmt, int iCol);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern long sqlite3_last_insert_rowid(IntPtr db);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern int sqlite3_changes(IntPtr db);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.StdCall)]
    public static extern IntPtr sqlite3_errmsg(IntPtr db);

    private static readonly IntPtr SQLITE_TRANSIENT = new IntPtr(-1);

    private static string Utf8Ptr(IntPtr p) {
        if (p == IntPtr.Zero) return "";
        int len = 0;
        while (Marshal.ReadByte(p, len) != 0) len++;
        byte[] buf = new byte[len];
        Marshal.Copy(p, buf, 0, len);
        return Encoding.UTF8.GetString(buf);
    }

    private static byte[] ToUtf8Null(string s) {
        var b = Encoding.UTF8.GetBytes(s);
        var r = new byte[b.Length + 1];
        Buffer.BlockCopy(b, 0, r, 0, b.Length);
        return r;
    }

    private static void BindParams(IntPtr stmt, object[] prms) {
        if (prms == null) return;
        for (int i = 0; i < prms.Length; i++) {
            object v = prms[i];
            int idx = i + 1;
            if (v == null) {
                sqlite3_bind_null(stmt, idx);
            } else if (v is int || v is long || v is bool) {
                long lv = (v is bool) ? (((bool)v) ? 1L : 0L) : Convert.ToInt64(v);
                sqlite3_bind_int64(stmt, idx, lv);
            } else if (v is double || v is float || v is decimal) {
                sqlite3_bind_double(stmt, idx, Convert.ToDouble(v));
            } else {
                var tb = Encoding.UTF8.GetBytes(v.ToString());
                sqlite3_bind_text(stmt, idx, tb, tb.Length, SQLITE_TRANSIENT);
            }
        }
    }

    public static List<Dictionary<string, object>> Query(string path, string sql, object[] prms = null) {
        IntPtr db;
        int rc = sqlite3_open_v2(path, out db, 1, IntPtr.Zero);
        if (rc != 0) throw new Exception("SQLite open RO failed: " + rc);
        try {
            IntPtr stmt;
            rc = sqlite3_prepare_v2(db, ToUtf8Null(sql), -1, out stmt, IntPtr.Zero);
            if (rc != 0) throw new Exception("SQLite prepare failed: " + Utf8Ptr(sqlite3_errmsg(db)));
            try {
                BindParams(stmt, prms);
                var list = new List<Dictionary<string, object>>();
                int cols = sqlite3_column_count(stmt);
                var names = new string[cols];
                for (int i = 0; i < cols; i++) names[i] = Utf8Ptr(sqlite3_column_name(stmt, i));
                while (sqlite3_step(stmt) == 100) {
                    var row = new Dictionary<string, object>();
                    for (int i = 0; i < cols; i++) {
                        int t = sqlite3_column_type(stmt, i);
                        if (t == 5) row[names[i]] = null;
                        else if (t == 1) row[names[i]] = sqlite3_column_int64(stmt, i);
                        else if (t == 2) row[names[i]] = sqlite3_column_double(stmt, i);
                        else row[names[i]] = Utf8Ptr(sqlite3_column_text(stmt, i));
                    }
                    list.Add(row);
                }
                return list;
            } finally {
                sqlite3_finalize(stmt);
            }
        } finally {
            sqlite3_close(db);
        }
    }

    public static long Exec(string path, string sql, object[] prms = null) {
        IntPtr db;
        int rc = sqlite3_open_v2(path, out db, 6, IntPtr.Zero); // READWRITE | CREATE
        if (rc != 0) throw new Exception("SQLite open RW failed: " + rc);
        try {
            IntPtr stmt;
            rc = sqlite3_prepare_v2(db, ToUtf8Null(sql), -1, out stmt, IntPtr.Zero);
            if (rc != 0) throw new Exception("SQLite prepare failed: " + Utf8Ptr(sqlite3_errmsg(db)));
            try {
                BindParams(stmt, prms);
                rc = sqlite3_step(stmt);
                if (rc != 101 && rc != 100) throw new Exception("SQLite exec failed: " + Utf8Ptr(sqlite3_errmsg(db)));
                return sqlite3_last_insert_rowid(db);
            } finally {
                sqlite3_finalize(stmt);
            }
        } finally {
            sqlite3_close(db);
        }
    }

    public static readonly object DbLock = new object();

    public static string IntegrityCheck(string path) {
        var r = Query(path, "PRAGMA integrity_check");
        if (r.Count == 0) return "empty";
        foreach (var kv in r[0]) return Convert.ToString(kv.Value);
        return "unknown";
    }

    public static List<Dictionary<string, object>> SafeQuery(string dbPath, string scratchDir, string sql, object[] prms = null) {
        if (!System.IO.File.Exists(dbPath)) return new List<Dictionary<string, object>>();
        Exception lastEx = null;
        for (int attempt = 0; attempt < 5; attempt++) {
            string snap = System.IO.Path.Combine(scratchDir, "ro_" + Guid.NewGuid().ToString("N") + ".db");
            try {
                System.IO.File.Copy(dbPath, snap, true);
                return Query(snap, sql, prms);
            } catch (Exception ex) {
                lastEx = ex;
                System.Threading.Thread.Sleep(150 * (attempt + 1));
            } finally {
                try { if (System.IO.File.Exists(snap)) System.IO.File.Delete(snap); } catch {}
            }
        }
        throw lastEx ?? new Exception("SQLite SafeQuery failed");
    }

    public static long SafeExec(string dbPath, string scratchDir, string sql, object[] prms = null) {
        if (!System.IO.File.Exists(dbPath)) throw new Exception("Database file not found: " + dbPath);
        lock (DbLock) {
            Exception lastEx = null;
            for (int attempt = 0; attempt < 8; attempt++) {
                if (System.IO.File.Exists(dbPath + "-wal") || System.IO.File.Exists(dbPath + "-shm") || System.IO.File.Exists(dbPath + "-journal")) {
                    lastEx = new Exception("SQLite is busy (active journal file found).");
                    System.Threading.Thread.Sleep(250 + attempt * 150);
                    continue;
                }
                string work = System.IO.Path.Combine(scratchDir, "rw_" + Guid.NewGuid().ToString("N") + ".db");
                string bak = dbPath + ".dash_bak";
                try {
                    var orig = new System.IO.FileInfo(dbPath);
                    long origLen = orig.Length;
                    DateTime origTime = orig.LastWriteTimeUtc;
                    System.IO.File.Copy(dbPath, work, true);
                    long id = Exec(work, sql, prms);
                    string ic = IntegrityCheck(work);
                    if (ic != "ok") throw new Exception("SQLite integrity check failed: " + ic);
                    var curr = new System.IO.FileInfo(dbPath);
                    if (curr.Length != origLen || curr.LastWriteTimeUtc != origTime) {
                        lastEx = new Exception("Database was updated concurrently - retrying.");
                        System.Threading.Thread.Sleep(200 + attempt * 150);
                        continue;
                    }
                    System.IO.File.Copy(dbPath, bak, true);
                    System.IO.File.Copy(work, dbPath, true);
                    return id;
                } catch (Exception ex) {
                    lastEx = ex;
                    System.Threading.Thread.Sleep(200 + attempt * 150);
                } finally {
                    try { if (System.IO.File.Exists(work)) System.IO.File.Delete(work); } catch {}
                }
            }
            throw lastEx ?? new Exception("SQLite SafeExec failed");
        }
    }
}
'@
if (-not ("DashSql" -as [type])) { Add-Type -TypeDefinition $sqlCode }

$Global:DashRuns = [hashtable]::Synchronized(@{})

function Ensure-RepriceRunsTable {
    $dbPath = Get-DbPath
    if (-not (Test-Path $dbPath)) { return }
    $tables = @([DashSql]::SafeQuery($dbPath, $ScratchDir, "SELECT name FROM sqlite_master WHERE type='table' AND name='reprice_runs'"))
    if ($tables.Count -eq 0) {
        $ddl = @"
CREATE TABLE IF NOT EXISTS reprice_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT DEFAULT 'bot',
    kind TEXT DEFAULT 'reprice',
    monitor_id INTEGER,
    chat_id INTEGER,
    sku TEXT DEFAULT '',
    title TEXT DEFAULT '',
    mode TEXT DEFAULT 'loop',
    dry_run INTEGER DEFAULT 1,
    status TEXT DEFAULT 'running',
    current_step INTEGER DEFAULT 0,
    max_steps INTEGER DEFAULT 0,
    progress_done INTEGER DEFAULT 0,
    progress_total INTEGER DEFAULT 0,
    start_cost REAL,
    current_cost REAL,
    target_cost REAL,
    min_cost REAL,
    step_amount REAL,
    seller TEXT DEFAULT '',
    last_message TEXT DEFAULT '',
    stop_requested INTEGER DEFAULT 0,
    started_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT '',
    started_ts REAL DEFAULT 0,
    updated_ts REAL DEFAULT 0
)
"@
        [void][DashSql]::SafeExec($dbPath, $ScratchDir, $ddl, $null)
    }
}

function Unix-Now {
    return [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
}

function Send-TelegramApi($envMap, $chatId, $text, $replyMarkup = $null) {
    $tok = $envMap["BOT_TOKEN"]
    if (-not $tok -or $tok -eq "YOUR_TELEGRAM_BOT_TOKEN" -or -not $chatId) { return $null }
    $payload = @{
        chat_id = [int64]$chatId
        text = [string]$text
        parse_mode = "HTML"
        disable_web_page_preview = $true
    }
    if ($null -ne $replyMarkup) { $payload["reply_markup"] = $replyMarkup }
    $js = New-Object System.Web.Script.Serialization.JavaScriptSerializer
    $json = $js.Serialize($payload)
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    $r = Invoke-RestMethod -Uri "https://api.telegram.org/bot$tok/sendMessage" -Method Post -Body $bytes -ContentType "application/json; charset=utf-8" -TimeoutSec 15
    return $r
}

function Merge-RunsPayload($dbRuns) {
    $byId = @{}
    $list = New-Object System.Collections.Generic.List[object]
    foreach ($r in $dbRuns) {
        $idKey = [string]$r["id"]
        $d = [ordered]@{}
        foreach ($kv in $r.GetEnumerator()) { $d[$kv.Key] = $kv.Value }
        $d["live"] = $false
        $d["wait_remaining_s"] = 0
        $d["current_item"] = ""
        $d["logs"] = @()
        $d["checked"] = 0
        $d["changed"] = 0
        $d["errors"] = 0
        if ($Global:DashRuns.ContainsKey($idKey)) {
            $live = $Global:DashRuns[$idKey]
            $d["live"] = $true
            $d["status"] = $live["status"]
            $d["current_step"] = $live["current_step"]
            $d["max_steps"] = $live["max_steps"]
            $d["progress_done"] = $live["progress_done"]
            $d["progress_total"] = $live["progress_total"]
            $d["current_cost"] = $live["current_cost"]
            $d["target_cost"] = $live["target_cost"]
            $d["seller"] = $live["seller"]
            $d["last_message"] = $live["last_message"]
            $d["wait_remaining_s"] = $live["wait_remaining_s"]
            $d["current_item"] = $live["current_item"]
            $d["stop_requested"] = if ($live["stop_requested"]) { 1 } else { $d["stop_requested"] }
            $d["updated_at"] = $live["updated_at"]
            $d["finished_at"] = $live["finished_at"]
            $d["checked"] = $live["checked"]
            $d["changed"] = $live["changed"]
            $d["errors"] = $live["errors"]
            $d["logs"] = [object[]]@($live["logs"].ToArray())
        }
        $byId[$idKey] = $true
        $list.Add($d)
    }
    foreach ($k in @($Global:DashRuns.Keys)) {
        if (-not $byId.ContainsKey([string]$k)) {
            $live = $Global:DashRuns[$k]
            $list.Insert(0, [ordered]@{
                id = $live["id"]
                source = $live["source"]
                kind = $live["kind"]
                monitor_id = $live["monitor_id"]
                chat_id = $live["chat_id"]
                sku = $live["sku"]
                title = $live["title"]
                mode = $live["mode"]
                dry_run = if ($live["dry_run"]) { 1 } else { 0 }
                status = $live["status"]
                current_step = $live["current_step"]
                max_steps = $live["max_steps"]
                progress_done = $live["progress_done"]
                progress_total = $live["progress_total"]
                start_cost = $live["start_cost"]
                current_cost = $live["current_cost"]
                target_cost = $live["target_cost"]
                min_cost = $live["min_cost"]
                step_amount = $live["step_amount"]
                seller = $live["seller"]
                last_message = $live["last_message"]
                stop_requested = if ($live["stop_requested"]) { 1 } else { 0 }
                started_at = $live["started_at"]
                updated_at = $live["updated_at"]
                finished_at = $live["finished_at"]
                live = $true
                wait_remaining_s = $live["wait_remaining_s"]
                current_item = $live["current_item"]
                checked = $live["checked"]
                changed = $live["changed"]
                errors = $live["errors"]
                logs = [object[]]@($live["logs"].ToArray())
            })
        }
    }
    return ,([object[]]$list.ToArray())
}

function Read-RunsPayload {
    Ensure-RepriceRunsTable
    $dbPath = Get-DbPath
    $dbRuns = @([DashSql]::SafeQuery($dbPath, $ScratchDir, "SELECT * FROM reprice_runs ORDER BY id DESC LIMIT 40"))
    $merged = Merge-RunsPayload $dbRuns
    $activeCount = @($merged | Where-Object { @("queued","running","waiting","stopping") -contains $_["status"] }).Count
    $envMap = Read-EnvMap
    return [ordered]@{
        ok = $true
        dry_run = Parse-Bool $envMap["AUTO_REPRICE_DRY_RUN"] $true
        telegram_configured = [bool]($envMap["BOT_TOKEN"] -and $envMap["BOT_TOKEN"] -ne "YOUR_TELEGRAM_BOT_TOKEN")
        active_count = $activeCount
        runs = $merged
    }
}

function Read-DbSnapshot {
    $dbPath = Get-DbPath
    if (-not (Test-Path $dbPath)) {
        return @{ path = $dbPath; mtime = "missing"; monitors = @(); seller_history = @(); reprice_logs = @(); reprice_approvals = @(); authorized_users = @(); reprice_runs = @() }
    }
    $fi = Get-Item $dbPath
    $snap = Join-Path $ScratchDir ("ro_" + [guid]::NewGuid().ToString("N") + ".db")
    Copy-Item $dbPath $snap -Force
    try {
        $tables = @([DashSql]::Query($snap, "SELECT name FROM sqlite_master WHERE type='table'") | ForEach-Object { [string]$_["name"] })
        $monitors = if ($tables -contains "buybox_monitors") { [DashSql]::Query($snap, "SELECT * FROM buybox_monitors ORDER BY id ASC") } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        $hist = if ($tables -contains "seller_history") {
            [DashSql]::Query($snap, "SELECT h.*, m.title, m.sku FROM seller_history h LEFT JOIN buybox_monitors m ON m.id = h.monitor_id ORDER BY h.id DESC LIMIT 100")
        } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        $rlogs = if ($tables -contains "reprice_logs") { [DashSql]::Query($snap, "SELECT * FROM reprice_logs ORDER BY id DESC LIMIT 150") } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        $rapps = if ($tables -contains "reprice_approvals") { [DashSql]::Query($snap, "SELECT * FROM reprice_approvals ORDER BY id DESC LIMIT 100") } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        $users = if ($tables -contains "authorized_users") { [DashSql]::Query($snap, "SELECT * FROM authorized_users ORDER BY added_at ASC") } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        $runs = if ($tables -contains "reprice_runs") { [DashSql]::Query($snap, "SELECT * FROM reprice_runs ORDER BY id DESC LIMIT 40") } else { (New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]') }
        return @{
            path = $dbPath
            mtime = $fi.LastWriteTime.ToString("dd-MMM HH:mm:ss")
            monitors = [object[]]@($monitors)
            seller_history = [object[]]@($hist)
            reprice_logs = [object[]]@($rlogs)
            reprice_approvals = [object[]]@($rapps)
            authorized_users = [object[]]@($users)
            reprice_runs = [object[]]@($runs)
        }
    } finally {
        Remove-Item $snap -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-DbWrite([scriptblock]$Action) {
    $dbPath = Get-DbPath
    if (-not (Test-Path $dbPath)) { throw "Database file not found: $dbPath" }
    [System.Threading.Monitor]::Enter([DashSql]::DbLock)
    try {
        $lastErr = $null
        for ($attempt = 0; $attempt -lt 8; $attempt++) {
            $busy = $false
            foreach ($sc in @("$dbPath-wal","$dbPath-shm","$dbPath-journal")) {
                if (Test-Path $sc) { $busy = $true; break }
            }
            if ($busy) {
                $lastErr = "SQLite is busy (active journal file found)."
                Start-Sleep -Milliseconds (250 + $attempt * 150)
                continue
            }
            $orig = Get-Item $dbPath
            $work = Join-Path $ScratchDir ("rw_" + [guid]::NewGuid().ToString("N") + ".db")
            $bak = "$dbPath.dash_bak"
            Copy-Item $dbPath $work -Force
            try {
                $result = & $Action $work
                $ic = [DashSql]::IntegrityCheck($work)
                if ($ic -ne "ok") { throw "SQLite integrity check failed: $ic" }
                $curr = Get-Item $dbPath
                if ($curr.Length -ne $orig.Length -or $curr.LastWriteTimeUtc -ne $orig.LastWriteTimeUtc) {
                    $lastErr = "Database was updated by the bot while saving."
                    Start-Sleep -Milliseconds (200 + $attempt * 150)
                    continue
                }
                Copy-Item $dbPath $bak -Force
                Copy-Item $work $dbPath -Force
                return $result
            } finally {
                Remove-Item $work -Force -ErrorAction SilentlyContinue
            }
        }
        throw "Database write failed after retries: $lastErr"
    } finally {
        [System.Threading.Monitor]::Exit([DashSql]::DbLock)
    }
}

function Read-Catalog {
    if (-not (Test-Path $CatalogPath)) { return @{ items = @(); mtime = "-" } }
    $fi = Get-Item $CatalogPath
    $parsed = Get-Content $CatalogPath -Raw | ConvertFrom-Json
    if ($parsed -is [System.Array] -and $parsed.Count -eq 1 -and $parsed[0] -is [System.Array]) { $parsed = $parsed[0] }
    if ($parsed -isnot [System.Array]) { $parsed = @($parsed) }
    return @{ items = $parsed; mtime = $fi.LastWriteTime.ToString("dd-MMM HH:mm:ss") }
}

function Read-ImageCache {
    $map = @{}
    if (-not (Test-Path $ImgCachePath)) { return $map }
    $obj = Get-Content $ImgCachePath -Raw | ConvertFrom-Json
    foreach ($prop in $obj.PSObject.Properties) {
        if ($prop.Value) { $map[$prop.Name.ToLower()] = [string]$prop.Value }
    }
    return $map
}

function Save-ImageCache($map) {
    $map | ConvertTo-Json -Depth 2 | Set-Content $ImgCachePath -Encoding UTF8
}

function Build-StatePayload {
    $envMap = Read-EnvMap
    $db = Read-DbSnapshot
    $cat = Read-Catalog
    $imgs = Read-ImageCache

    $monByUrl = @{}
    $monBySku = @{}
    foreach ($m in $db.monitors) {
        $nu = (Norm-Url $m["url"]).ToLower()
        if ($nu -and -not $monByUrl.ContainsKey($nu)) { $monByUrl[$nu] = $m }
        $ns = Norm-Sku $m["sku"]
        if ($ns -and -not $monBySku.ContainsKey($ns)) { $monBySku[$ns] = $m }
    }

    $usedMonIds = @{}
    $products = New-Object System.Collections.Generic.List[object]

    foreach ($p in $cat.items) {
        $nu = (Norm-Url $p.url).ToLower()
        $ns = Norm-Sku $p.sku
        $mon = $null
        if ($nu -and $monByUrl.ContainsKey($nu)) { $mon = $monByUrl[$nu] }
        elseif ($ns -and $monBySku.ContainsKey($ns)) { $mon = $monBySku[$ns] }
        if ($mon) { $usedMonIds[[int64]$mon["id"]] = $true }

        $imgUrl = if ($p.image_url) { [string]$p.image_url } elseif ($nu -and $imgs.ContainsKey($nu)) { $imgs[$nu] } else { "" }

        $products.Add([ordered]@{
            key = "emis|$($p.sku)|$nu"
            product_type = $p.product_type
            title = if ($p.title) { $p.title } elseif ($mon) { $mon["title"] } else { $p.sku }
            url = if ($p.url) { $p.url } elseif ($mon) { $mon["url"] } else { "" }
            category = $p.category
            brand = $p.brand
            sku = $p.sku
            mrp = $p.mrp
            selling_price = $p.selling_price
            cost_price = $p.cost_price
            buybox_cost = if ($p.buybox_cost) { $p.buybox_cost } else { "NA" }
            quantity = $p.quantity
            dimensions = $p.dimensions
            weight = $p.weight
            stock_status = $p.stock_status
            hsn_code = $p.hsn_code
            gst = $p.gst
            image_url = $imgUrl
            tracked = ($null -ne $mon)
            monitor_id = if ($mon) { $mon["id"] } else { $null }
            chat_id = if ($mon) { $mon["chat_id"] } else { $null }
            seller = if ($mon) { $mon["seller"] } else { "" }
            last_checked = if ($mon) { $mon["last_checked"] } else { "" }
            min_cost_price = if ($mon) { $mon["min_cost_price"] } else { $null }
            price_step = if ($mon) { $mon["price_step"] } else { $null }
            auto_reprice = if ($mon) { [bool]$mon["auto_reprice"] } else { $false }
        })
    }

    # Include any tracked monitors not present in emis_catalog.json (e.g. old slugs, #30, #82)
    foreach ($m in $db.monitors) {
        if ($usedMonIds.ContainsKey([int64]$m["id"])) { continue }
        $nu = (Norm-Url $m["url"]).ToLower()
        $imgUrl = if ($nu -and $imgs.ContainsKey($nu)) { $imgs[$nu] } else { "" }
        $products.Add([ordered]@{
            key = "mon|$($m['id'])"
            product_type = "Tracked"
            title = if ($m["title"]) { $m["title"] } else { $m["sku"] }
            url = $m["url"]
            category = "Tracked Only"
            brand = ""
            sku = $m["sku"]
            mrp = ""
            selling_price = $m["price"]
            cost_price = $m["last_emis_cost"]
            buybox_cost = if ($m["last_emis_buybox_cost"]) { $m["last_emis_buybox_cost"] } else { "NA" }
            quantity = $m["last_emis_qty"]
            dimensions = ""
            weight = ""
            stock_status = if ($m["last_emis_stock"]) { $m["last_emis_stock"] } else { "Unknown" }
            hsn_code = ""
            gst = ""
            image_url = $imgUrl
            tracked = $true
            monitor_id = $m["id"]
            chat_id = $m["chat_id"]
            seller = $m["seller"]
            last_checked = $m["last_checked"]
            min_cost_price = $m["min_cost_price"]
            price_step = $m["price_step"]
            auto_reprice = [bool]$m["auto_reprice"]
        })
    }

    $mergedRuns = Merge-RunsPayload $db.reprice_runs
    $activeRunsCount = @($mergedRuns | Where-Object { @("queued","running","waiting","stopping") -contains $_["status"] }).Count
    $admins = [int64[]](Parse-IntList $envMap["ADMIN_CHAT_IDS"])
    $meta = [ordered]@{
        target_seller = if ($envMap["TARGET_SELLER"]) { $envMap["TARGET_SELLER"] } else { "WEXPO TECHNOLOGIES" }
        dry_run = Parse-Bool $envMap["AUTO_REPRICE_DRY_RUN"] $true
        emis_base_url = if ($envMap["EMIS_BASE_URL"]) { $envMap["EMIS_BASE_URL"] } else { "https://emis.snapmint.com" }
        emis_configured = [bool]($envMap["EMIS_EMAIL"] -and $envMap["EMIS_PASSWORD"])
        telegram_configured = [bool]($envMap["BOT_TOKEN"] -and $envMap["BOT_TOKEN"] -ne "YOUR_TELEGRAM_BOT_TOKEN")
        default_step = if ($envMap["DEFAULT_PRICE_STEP"]) { [double]$envMap["DEFAULT_PRICE_STEP"] } else { 100 }
        reprice_wait_seconds = if ($envMap["REPRICE_WAIT_SECONDS"]) { [int]$envMap["REPRICE_WAIT_SECONDS"] } else { 60 }
        max_reprice_steps = if ($envMap["MAX_REPRICE_STEPS"]) { [int]$envMap["MAX_REPRICE_STEPS"] } else { 20 }
        check_interval_seconds = if ($envMap["CHECK_INTERVAL_SECONDS"]) { [int]$envMap["CHECK_INTERVAL_SECONDS"] } else { 3600 }
        admin_chat_ids = $admins
        default_owner_chat_id = if ($db.monitors.Count -gt 0) { $db.monitors[0]["chat_id"] } elseif ($admins.Count -gt 0) { $admins[0] } else { 842060047 }
        db_path = $db.path
        db_mtime = $db.mtime
        catalog_mtime = $cat.mtime
        active_runs_count = $activeRunsCount
    }

    return [ordered]@{
        ok = $true
        meta = $meta
        products = [object[]]$products.ToArray()
        monitors = [object[]]@($db.monitors)
        seller_history = [object[]]@($db.seller_history)
        reprice_logs = [object[]]@($db.reprice_logs)
        reprice_approvals = [object[]]@($db.reprice_approvals)
        authorized_users = [object[]]@($db.authorized_users)
        runs = $mergedRuns
    }
}

function Fetch-SnapmintPdp($url) {
    $clean = Norm-Url $url
    if ($clean -notmatch '^https?://(?:www\.)?snapmint\.com/p/') {
        throw "Only snapmint.com/p/ product URLs are supported"
    }
    $r = Invoke-WebRequest -Uri $clean -UseBasicParsing -TimeoutSec 20 -Headers @{
        "User-Agent" = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
        "Accept-Language" = "en-IN,en;q=0.9"
        "Cache-Control" = "no-cache"
    }
    $html = $r.Content
    $h1 = [regex]::Match($html, '(?is)<h1[^>]*>(.*?)</h1>')
    $title = if ($h1.Success) { Clean-HtmlText $h1.Groups[1].Value } else { "" }
    $sm = [regex]::Match($html, '(?is)Sold\s*By\s*:\s*</span>\s*<button[^>]*>.*?<span[^>]*>([^<]+)</span>')
    $seller = if ($sm.Success) { [System.Net.WebUtility]::HtmlDecode($sm.Groups[1].Value).Trim() } else { "UNKNOWN / NOT FOUND" }
    $textOnly = Clean-HtmlText ([regex]::Replace($html, '(?is)<script[^>]*>.*?</script>|<style[^>]*>.*?</style>', ' '))
    $pm = [regex]::Match($textOnly, '\u20B9\s?[\d,]+')
    $price = if ($pm.Success) { $pm.Value.Replace(" ", "") } else { "N/A" }
    $im = [regex]::Match($html, 'https://images\.snapmint\.com/product_assets/images/[^"''\s<>\\]+/(?:thumb|large|original)/[^"''\s<>\\]+')
    $img = if ($im.Success) { $im.Value -replace '/(?:large|original)/', '/thumb/' } else { "" }
    return @{ url = $clean; title = $title; seller = $seller; price = $price; image_url = $img }
}

function Emis-Login($envMap) {
    $base = ($envMap["EMIS_BASE_URL"]).TrimEnd("/")
    if (-not $envMap["EMIS_EMAIL"] -or -not $envMap["EMIS_PASSWORD"]) { throw "EMIS credentials missing in .env" }
    $sess = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    $lp = Invoke-WebRequest -Uri "$base/merchant_users/sign_in" -WebSession $sess -UseBasicParsing -TimeoutSec 20
    if ($lp.Content -notmatch 'name="authenticity_token"\s+value="([^"]+)"') { throw "CSRF token missing on sign_in" }
    $tok = [System.Net.WebUtility]::HtmlDecode($Matches[1])
    $body = @{
        "utf8" = [char]0x2713
        "authenticity_token" = $tok
        "merchant_user[email]" = $envMap["EMIS_EMAIL"]
        "merchant_user[password]" = $envMap["EMIS_PASSWORD"]
    }
    $lr = Invoke-WebRequest -Uri "$base/merchant_users/sign_in" -Method Post -Body $body -WebSession $sess -UseBasicParsing -TimeoutSec 20 -MaximumRedirection 5
    if ($lr.BaseResponse.ResponseUri.AbsoluteUri -match 'sign_in') { throw "EMIS login rejected" }
    return @{ base = $base; sess = $sess }
}

function Parse-EmisRows($html, $ptype) {
    $out = New-Object System.Collections.Generic.List[object]
    $tbodyM = [regex]::Match($html, '(?is)<table[^>]*id="datatable_products"[^>]*>.*?<tbody[^>]*>(.*?)</tbody>')
    if (-not $tbodyM.Success) { return $out }
    $csrfM = [regex]::Match($html, '(?is)<form[^>]*id="priceUpdateForm"[^>]*>.*?name="authenticity_token"\s+value="([^"]+)"')
    $csrf = if ($csrfM.Success) { [System.Net.WebUtility]::HtmlDecode($csrfM.Groups[1].Value) } else { "" }

    foreach ($rm in [regex]::Matches($tbodyM.Groups[1].Value, '(?is)<tr[^>]*>(.*?)</tr>')) {
        $tr = $rm.Groups[1].Value
        if ($tr -notmatch 'updatePriceModal') { continue }
        $tds = [regex]::Matches($tr, '(?is)<td[^>]*>(.*?)</td>')
        if ($tds.Count -lt 15) { continue }
        $nameTd = $tds[1].Groups[1].Value
        $urlM = [regex]::Match($nameTd, 'href="(https?://[^"]+)"')
        $snapUrl = if ($urlM.Success) { Norm-Url ([System.Net.WebUtility]::HtmlDecode($urlM.Groups[1].Value)) } else { "" }
        $skuM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-sku="([^"]*)"')
        $typeM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-type="([^"]*)"')
        $mrpM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-mrp="([^"]*)"')
        $priceM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-price="([^"]*)"')
        $costM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-cost-price="([^"]*)"')
        $qtyM = [regex]::Match($tr, 'href="#updateQuantityModal"[^>]*data-quantity="([^"]*)"')
        $sku = if ($skuM.Success) { Clean-HtmlText $skuM.Groups[1].Value } else { Clean-HtmlText $tds[4].Groups[1].Value }
        $out.Add([PSCustomObject]@{
            product_type = $ptype
            product_master_type = if ($typeM.Success) { Clean-HtmlText $typeM.Groups[1].Value } else { "product_master_merchant" }
            title = Clean-HtmlText $nameTd
            url = $snapUrl
            category = Clean-HtmlText $tds[2].Groups[1].Value
            brand = Clean-HtmlText $tds[3].Groups[1].Value
            sku = $sku
            mrp = if ($mrpM.Success) { Clean-HtmlText $mrpM.Groups[1].Value } else { Clean-HtmlText $tds[5].Groups[1].Value }
            selling_price = if ($priceM.Success) { Clean-HtmlText $priceM.Groups[1].Value } else { Clean-HtmlText $tds[6].Groups[1].Value }
            cost_price = if ($costM.Success) { Clean-HtmlText $costM.Groups[1].Value } else { Clean-HtmlText $tds[7].Groups[1].Value }
            buybox_cost = Clean-HtmlText $tds[8].Groups[1].Value
            quantity = if ($qtyM.Success) { Clean-HtmlText $qtyM.Groups[1].Value } else { Clean-HtmlText $tds[9].Groups[1].Value }
            dimensions = Clean-HtmlText $tds[10].Groups[1].Value
            weight = Clean-HtmlText $tds[11].Groups[1].Value
            stock_status = Clean-HtmlText $tds[12].Groups[1].Value
            hsn_code = Clean-HtmlText $tds[13].Groups[1].Value
            gst = Clean-HtmlText $tds[14].Groups[1].Value
            image_url = ""
            csrf = $csrf
        })
    }
    return $out
}

function Fetch-EmisBySku($envMap, $sku) {
    $ctx = Emis-Login $envMap
    $enc = [System.Uri]::EscapeDataString($sku)
    $wanted = Norm-Sku $sku
    foreach ($pt in @("Electronics", "Fashion")) {
        $qUrl = "$($ctx.base)/merchants/product_list?utf8=%E2%9C%93&product_type=$pt&category_name=&brand_name=&sku=$enc&quantity_type=%3D&quantity_value="
        $pr = Invoke-WebRequest -Uri $qUrl -WebSession $ctx.sess -UseBasicParsing -TimeoutSec 25
        $rows = Parse-EmisRows $pr.Content $pt
        $matches = @($rows | Where-Object { (Norm-Sku $_.sku) -eq $wanted })
        if ($matches.Count -gt 1) { throw "Ambiguous SKU '$sku': $($matches.Count) exact rows" }
        if ($matches.Count -eq 1) { return @{ ctx = $ctx; prod = $matches[0] } }
    }
    throw "SKU '$sku' not found on EMIS"
}

function Send-Json($resp, $obj, [int]$status = 200) {
    $js = New-Object System.Web.Script.Serialization.JavaScriptSerializer
    $js.MaxJsonLength = [int]::MaxValue
    $js.RecursionLimit = 32
    $json = $js.Serialize($obj)
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    $resp.StatusCode = $status
    $resp.ContentType = "application/json; charset=utf-8"
    $resp.Headers["Cache-Control"] = "no-store"
    $resp.ContentLength64 = $bytes.Length
    $resp.OutputStream.Write($bytes, 0, $bytes.Length)
    $resp.Close()
}

function Read-JsonBody($req) {
    $sr = New-Object System.IO.StreamReader($req.InputStream, [System.Text.Encoding]::UTF8)
    try {
        $raw = $sr.ReadToEnd()
        if (-not $raw) { return @{} }
        return ($raw | ConvertFrom-Json)
    } finally {
        $sr.Close()
    }
}

$listener = New-Object System.Net.HttpListener
$prefix = "http://127.0.0.1:$Port/"
$listener.Prefixes.Add($prefix)
$listener.Start()
try { Ensure-RepriceRunsTable } catch { Write-Output "WARN_SCHEMA=$($_.Exception.Message)" }
Write-Output "WEXPO_DASHBOARD_RUNNING=$prefix"
Write-Output "DB_SOURCE=$(Get-DbPath)"
[Console]::Out.Flush()

$mimeMap = @{
    ".html" = "text/html; charset=utf-8"
    ".css"  = "text/css; charset=utf-8"
    ".js"   = "application/javascript; charset=utf-8"
    ".svg"  = "image/svg+xml"
    ".png"  = "image/png"
    ".jpg"  = "image/jpeg"
    ".json" = "application/json; charset=utf-8"
}

try {
    while ($listener.IsListening) {
        $context = $listener.GetContext()
        $req = $context.Request
        $resp = $context.Response
        $path = $req.Url.AbsolutePath

        try {
            if ($req.HttpMethod -eq "GET" -and ($path -eq "/" -or $path -eq "/index.html" -or $path -eq "/styles.css" -or $path -eq "/app.js")) {
                $rel = if ($path -eq "/") { "index.html" } else { $path.TrimStart("/") }
                $full = [System.IO.Path]::GetFullPath((Join-Path $WebDir $rel))
                if (-not $full.StartsWith([System.IO.Path]::GetFullPath($WebDir)) -or -not (Test-Path $full)) {
                    $resp.StatusCode = 404
                    $resp.Close()
                    continue
                }
                $ext = [System.IO.Path]::GetExtension($full).ToLower()
                $bytes = [System.IO.File]::ReadAllBytes($full)
                $resp.StatusCode = 200
                $resp.ContentType = if ($mimeMap.ContainsKey($ext)) { $mimeMap[$ext] } else { "application/octet-stream" }
                $resp.Headers["Cache-Control"] = "no-store"
                $resp.ContentLength64 = $bytes.Length
                $resp.OutputStream.Write($bytes, 0, $bytes.Length)
                $resp.Close()
                continue
            }

            if ($req.HttpMethod -eq "GET" -and $path -eq "/api/state") {
                Send-Json $resp (Build-StatePayload)
                continue
            }

            if ($req.HttpMethod -eq "GET" -and $path -eq "/api/runs") {
                Send-Json $resp (Read-RunsPayload)
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/run/stop") {
                Ensure-RepriceRunsTable
                $b = Read-JsonBody $req
                $dbPath = Get-DbPath
                $ts = Now-Ist
                $nowUnix = Unix-Now
                $stopped = 0
                if ($b.all) {
                    foreach ($k in @($Global:DashRuns.Keys)) {
                        $lr = $Global:DashRuns[$k]
                        if (@("queued","running","waiting","stopping") -contains $lr["status"]) {
                            $lr["stop_requested"] = $true
                            $lr["status"] = "stopping"
                            $lr["last_message"] = "Stop requested..."
                            $stopped++
                        }
                    }
                    [void][DashSql]::SafeExec($dbPath, $ScratchDir, "UPDATE reprice_runs SET stop_requested=1, status='stopping', updated_at=?, updated_ts=? WHERE status IN ('queued','running','waiting','stopping')", @($ts, $nowUnix))
                    Send-Json $resp @{ ok = $true; message = "Stop signal sent to all active runs (website + bot)." }
                    continue
                }
                $rid = [int64]$b.run_id
                if ($rid -le 0) { throw "run_id required" }
                $rk = [string]$rid
                if ($Global:DashRuns.ContainsKey($rk)) {
                    $lr = $Global:DashRuns[$rk]
                    $lr["stop_requested"] = $true
                    $lr["status"] = "stopping"
                    $lr["last_message"] = "Stop requested..."
                }
                [void][DashSql]::SafeExec($dbPath, $ScratchDir, "UPDATE reprice_runs SET stop_requested=1, status='stopping', updated_at=?, updated_ts=? WHERE id=? AND status IN ('queued','running','waiting','stopping')", @($ts, $nowUnix, $rid))
                Send-Json $resp @{ ok = $true; message = "Stop signal sent to Run #$rid." }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/check/start") {
                Ensure-RepriceRunsTable
                $b = Read-JsonBody $req
                $scope = if ($b.scope) { ([string]$b.scope).ToLower() } else { "all" }
                if (@("all","lost","winning","ruled","single") -notcontains $scope) { throw "Invalid check scope" }
                foreach ($k in @($Global:DashRuns.Keys)) {
                    $lr = $Global:DashRuns[$k]
                    if ($lr["kind"] -eq "check" -and @("queued","running","waiting","stopping") -contains $lr["status"]) {
                        throw "A Buy Box check (#$($lr['id'])) is already running. Stop it or wait for it to finish."
                    }
                }
                $envMap = Read-EnvMap
                $targetSeller = if ($envMap["TARGET_SELLER"]) { $envMap["TARGET_SELLER"].ToUpper() } else { "WEXPO TECHNOLOGIES" }
                $notifyTg = [bool]$b.notify_telegram
                $dbPath = Get-DbPath
                $allMons = @([DashSql]::SafeQuery($dbPath, $ScratchDir, "SELECT * FROM buybox_monitors ORDER BY id ASC"))
                $targets = @()
                if ($scope -eq "single") {
                    $mid = [int64]$b.monitor_id
                    $targets = @($allMons | Where-Object { [int64]$_["id"] -eq $mid })
                } elseif ($scope -eq "lost") {
                    $targets = @($allMons | Where-Object { $s = ([string]$_["seller"]).ToUpper(); $s -notmatch [regex]::Escape($targetSeller) })
                } elseif ($scope -eq "winning") {
                    $targets = @($allMons | Where-Object { $s = ([string]$_["seller"]).ToUpper(); $s -match [regex]::Escape($targetSeller) })
                } elseif ($scope -eq "ruled") {
                    $targets = @($allMons | Where-Object { $null -ne $_["min_cost_price"] -and [double]$_["min_cost_price"] -gt 0 })
                } else {
                    $targets = $allMons
                }
                if ($targets.Count -eq 0) { throw "No tracked products match scope '$scope'." }

                $ownerChat = if ($targets[0]["chat_id"]) { [int64]$targets[0]["chat_id"] } else { 5267118553L }
                $ts = Now-Ist
                $nowUnix = Unix-Now
                $runTitle = if ($targets.Count -eq 1) { if ($targets[0]["title"]) { [string]$targets[0]["title"] } else { [string]$targets[0]["sku"] } } else { "Check $scope ($($targets.Count) products)" }
                $runSku = if ($targets.Count -eq 1) { [string]$targets[0]["sku"] } else { "" }
                $monIdVal = if ($targets.Count -eq 1) { [int64]$targets[0]["id"] } else { $null }

                $runId = [DashSql]::SafeExec($dbPath, $ScratchDir, @"
INSERT INTO reprice_runs (source,kind,monitor_id,chat_id,sku,title,mode,dry_run,status,current_step,max_steps,progress_done,progress_total,seller,last_message,stop_requested,started_at,updated_at,finished_at,started_ts,updated_ts)
VALUES ('web','check',?,?,?,?,?,1,'running',0,?,0,?,?,'Starting check...',0,?,?,'',?,?)
"@, @($monIdVal, $ownerChat, $runSku, $runTitle, $scope, $targets.Count, $targets.Count, "", $ts, $ts, $nowUnix, $nowUnix))

                $logsList = [System.Collections.ArrayList]::Synchronized((New-Object System.Collections.ArrayList))
                [void]$logsList.Add("[$ts] Started web check ($scope): $($targets.Count) product(s)")
                $entry = [hashtable]::Synchronized(@{
                    id = $runId; source = "web"; kind = "check"; monitor_id = $monIdVal; chat_id = $ownerChat
                    sku = $runSku; title = $runTitle; mode = $scope; dry_run = $true; status = "running"
                    current_step = 0; max_steps = $targets.Count; progress_done = 0; progress_total = $targets.Count
                    start_cost = $null; current_cost = $null; target_cost = $null; min_cost = $null; step_amount = $null
                    seller = ""; last_message = "Starting check ($($targets.Count) products)..."; stop_requested = $false
                    started_at = $ts; updated_at = $ts; finished_at = ""; wait_remaining_s = 0; current_item = ""
                    checked = 0; changed = 0; errors = 0; logs = $logsList
                })
                $Global:DashRuns[[string]$runId] = $entry

                $targetsClean = @()
                foreach ($t in $targets) {
                    $targetsClean += @{ id = [int64]$t["id"]; chat_id = [int64]$t["chat_id"]; url = [string]$t["url"]; sku = [string]$t["sku"]; title = [string]$t["title"]; seller = [string]$t["seller"] }
                }

                $rs = [runspacefactory]::CreateRunspace()
                $rs.Open()
                $ps = [powershell]::Create()
                $ps.Runspace = $rs
                [void]$ps.AddScript({
                    param($entry, $targets, $dbPath, $scratchDir, $envMap, $notifyTg, $targetSeller)
                    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                    function IstNow {
                        $ist = [TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
                        return [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $ist).ToString("dd-MMM-yyyy hh:mm tt 'IST'")
                    }
                    function UnixNow { return [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 }
                    function CleanTxt($h) {
                        if (-not $h) { return "" }
                        $t = [regex]::Replace($h, '<[^>]+>', ' ')
                        $t = [System.Net.WebUtility]::HtmlDecode($t).Replace([char]0x00A0, ' ')
                        return ([regex]::Replace($t, '\s+', ' ')).Trim()
                    }
                    function AddLog($m) {
                        $ts = (Get-Date).ToString("HH:mm:ss")
                        [void]$entry["logs"].Add("[$ts] $m")
                        while ($entry["logs"].Count -gt 60) { $entry["logs"].RemoveAt(0) }
                        $entry["last_message"] = $m
                        $entry["updated_at"] = (IstNow)
                    }
                    function SendTg($chatId, $text) {
                        if (-not $notifyTg) { return }
                        $tok = $envMap["BOT_TOKEN"]
                        if (-not $tok -or $tok -eq "YOUR_TELEGRAM_BOT_TOKEN") { return }
                        try {
                            Add-Type -AssemblyName System.Web.Extensions -ErrorAction SilentlyContinue
                            $js = New-Object System.Web.Script.Serialization.JavaScriptSerializer
                            $bytes = [System.Text.Encoding]::UTF8.GetBytes($js.Serialize(@{ chat_id=[int64]$chatId; text=$text; parse_mode="HTML"; disable_web_page_preview=$true }))
                            $null = Invoke-RestMethod -Uri "https://api.telegram.org/bot$tok/sendMessage" -Method Post -Body $bytes -ContentType "application/json; charset=utf-8" -TimeoutSec 12
                        } catch {}
                    }
                    function StopFlagged {
                        if ($entry["stop_requested"]) { return $true }
                        try {
                            $r = [DashSql]::SafeQuery($dbPath, $scratchDir, "SELECT stop_requested FROM reprice_runs WHERE id=?", @([int64]$entry["id"]))
                            if ($r.Count -gt 0 -and [int64]$r[0]["stop_requested"] -ne 0) { $entry["stop_requested"] = $true; return $true }
                        } catch {}
                        return $false
                    }
                    $checked = 0; $changed = 0; $errors = 0; $stopped = $false
                    try {
                        for ($i = 0; $i -lt $targets.Count; $i++) {
                            if (StopFlagged) { $stopped = $true; AddLog "Check stopped by user."; break }
                            $t = $targets[$i]
                            $lbl = if ($t.sku) { $t.sku } elseif ($t.title) { $t.title } else { "#$($t.id)" }
                            $entry["current_step"] = $i + 1
                            $entry["progress_done"] = $i
                            $entry["current_item"] = $lbl
                            AddLog "Checking $($i + 1)/$($targets.Count): $lbl"
                            try {
                                $cleanUrl = $t.url.Split('?')[0].Split('#')[0].TrimEnd('/')
                                if ($cleanUrl -notmatch '^https?://(?:www\.)?snapmint\.com/p/') { throw "Invalid Snapmint URL" }
                                $resp = Invoke-WebRequest -Uri $cleanUrl -UseBasicParsing -TimeoutSec 20 -Headers @{
                                    "User-Agent" = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36"
                                    "Cache-Control" = "no-cache"
                                }
                                $h = $resp.Content
                                $h1 = [regex]::Match($h, '(?is)<h1[^>]*>(.*?)</h1>')
                                $newTitle = if ($h1.Success) { CleanTxt $h1.Groups[1].Value } else { $t.title }
                                $sm = [regex]::Match($h, '(?is)Sold\s*By\s*:\s*</span>\s*<button[^>]*>.*?<span[^>]*>([^<]+)</span>')
                                $newSeller = if ($sm.Success) { [System.Net.WebUtility]::HtmlDecode($sm.Groups[1].Value).Trim() } else { "UNKNOWN / NOT FOUND" }
                                $txtOnly = CleanTxt ([regex]::Replace($h, '(?is)<script[^>]*>.*?</script>|<style[^>]*>.*?</style>', ' '))
                                $pm = [regex]::Match($txtOnly, '\u20B9\s?[\d,]+')
                                $newPrice = if ($pm.Success) { $pm.Value.Replace(" ", "") } else { "N/A" }
                                $ts = IstNow
                                $sellerChanged = $newSeller.ToUpper() -ne ($t.seller.Trim().ToUpper())
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET title=?, seller=?, price=?, last_checked=?, last_error='' WHERE id=?", @($newTitle, $newSeller, $newPrice, $ts, [int64]$t.id))
                                if ($sellerChanged) {
                                    $changed++
                                    $entry["changed"] = $changed
                                    [void][DashSql]::SafeExec($dbPath, $scratchDir, "INSERT INTO seller_history (monitor_id,old_seller,new_seller,price,changed_at) VALUES (?,?,?,?,?)", @([int64]$t.id, $t.seller, $newSeller, $newPrice, $ts))
                                    AddLog "CHANGED: $lbl | $($t.seller) -> $newSeller ($newPrice)"
                                    SendTg $t.chat_id "🔄 <b>SELLER CHANGED (Web Check)</b>`n<b>$newTitle</b>`nSKU: <code>$($t.sku)</code>`n$($t.seller) → <b>$newSeller</b> ($newPrice)"
                                } else {
                                    $tag = if ($newSeller.ToUpper() -match [regex]::Escape($targetSeller)) { "WIN" } elseif ($newSeller.ToUpper().StartsWith("UNKNOWN")) { "UNK" } else { "LOST" }
                                    AddLog "[$tag] $lbl -> $newSeller ($newPrice)"
                                }
                                $checked++
                                $entry["checked"] = $checked
                                $entry["seller"] = $newSeller
                            } catch {
                                $errors++
                                $entry["errors"] = $errors
                                $errMsg = $_.Exception.Message
                                try { [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET last_checked=?, last_error=? WHERE id=?", @((IstNow), $errMsg.Substring(0, [Math]::Min(280, $errMsg.Length)), [int64]$t.id)) } catch {}
                                AddLog "ERR: $lbl - $errMsg"
                            }
                            $entry["progress_done"] = $i + 1
                            if ($i % 3 -eq 2 -or $i + 1 -eq $targets.Count) {
                                try {
                                    [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE reprice_runs SET progress_done=?, current_step=?, seller=?, last_message=?, updated_at=?, updated_ts=? WHERE id=?", @($i + 1, $i + 1, [string]$entry["seller"], [string]$entry["last_message"], (IstNow), (UnixNow), [int64]$entry["id"]))
                                } catch {}
                            }
                            if ($i + 1 -lt $targets.Count -and -not $entry["stop_requested"]) { Start-Sleep -Milliseconds 1200 }
                        }
                        $finalStatus = if ($stopped) { "stopped" } else { "completed" }
                        $finTs = IstNow
                        $summary = "$(if ($stopped) {'Stopped'} else {'Done'}): $checked/$($targets.Count) checked, $changed changed, $errors errors"
                        $entry["finished_at"] = $finTs
                        $entry["current_item"] = ""
                        AddLog $summary
                        [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE reprice_runs SET status=?, progress_done=?, seller=?, last_message=?, finished_at=?, updated_at=?, updated_ts=? WHERE id=?", @($finalStatus, $checked + $errors, [string]$entry["seller"], $summary, $finTs, $finTs, (UnixNow), [int64]$entry["id"]))
                        $entry["status"] = $finalStatus
                        SendTg $entry["chat_id"] "✅ <b>Web Check $(if ($stopped) {'Stopped'} else {'Complete'})</b>`n$summary"
                    } catch {
                        $err = $_.Exception.Message
                        $entry["status"] = "failed"
                        $entry["finished_at"] = IstNow
                        AddLog "FATAL: $err"
                        try { [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE reprice_runs SET status='failed', last_message=?, finished_at=?, updated_at=?, updated_ts=? WHERE id=?", @($err, $entry["finished_at"], $entry["finished_at"], (UnixNow), [int64]$entry["id"])) } catch {}
                    }
                }).AddArgument($entry).AddArgument($targetsClean).AddArgument($dbPath).AddArgument($ScratchDir).AddArgument($envMap).AddArgument($notifyTg).AddArgument($targetSeller)
                $null = $ps.BeginInvoke()

                Send-Json $resp @{ ok = $true; run_id = $runId; count = $targetsClean.Count; message = "Started Buy Box check (#$runId) for $($targetsClean.Count) product(s)." }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/reprice/start") {
                Ensure-RepriceRunsTable
                $b = Read-JsonBody $req
                $envMap = Read-EnvMap
                $envDryRun = Parse-Bool $envMap["AUTO_REPRICE_DRY_RUN"] $true
                $reqMode = if ($b.mode) { ([string]$b.mode).ToLower() } else { "dry" }
                if (@("dry","once","loop") -notcontains $reqMode) { throw "Invalid mode (use dry, once, or loop)" }
                $effDryRun = ($reqMode -eq "dry") -or $envDryRun
                $targetType = if ($b.target) { ([string]$b.target).ToLower() } else { "single" }
                $defaultMax = if ($envMap["MAX_REPRICE_STEPS"]) { [int]$envMap["MAX_REPRICE_STEPS"] } else { 20 }
                $defaultWait = if ($envMap["REPRICE_WAIT_SECONDS"]) { [int]$envMap["REPRICE_WAIT_SECONDS"] } else { 60 }
                $maxSteps = if ($reqMode -eq "once" -or $reqMode -eq "dry") { 1 } elseif ($b.max_steps) { [Math]::Max(1, [Math]::Min($defaultMax, [int]$b.max_steps)) } else { $defaultMax }
                $waitSec = if ($b.wait_seconds) { [Math]::Max(15, [Math]::Min(600, [int]$b.wait_seconds)) } else { $defaultWait }
                $notifyTg = [bool]$b.notify_telegram
                $targetSeller = if ($envMap["TARGET_SELLER"]) { $envMap["TARGET_SELLER"].ToUpper() } else { "WEXPO TECHNOLOGIES" }
                $defaultStep = if ($envMap["DEFAULT_PRICE_STEP"]) { [double]$envMap["DEFAULT_PRICE_STEP"] } else { 100.0 }
                $dbPath = Get-DbPath

                $allMons = @([DashSql]::SafeQuery($dbPath, $ScratchDir, "SELECT * FROM buybox_monitors ORDER BY id ASC"))
                $targets = @()
                if ($targetType -eq "single") {
                    if ($b.monitor_id) {
                        $mid = [int64]$b.monitor_id
                        $targets = @($allMons | Where-Object { [int64]$_["id"] -eq $mid })
                    } elseif ($b.sku) {
                        $ws = Norm-Sku $b.sku
                        $targets = @($allMons | Where-Object { (Norm-Sku $_["sku"]) -eq $ws })
                    }
                    if ($targets.Count -eq 0) { throw "Save a Minimum Cost rule on this product first so it is tracked." }
                } elseif ($targetType -eq "all_eligible") {
                    $targets = @($allMons | Where-Object {
                        $s = ([string]$_["seller"]).ToUpper()
                        ($null -ne $_["min_cost_price"] -and [double]$_["min_cost_price"] -gt 0 -and [int64]$_["auto_reprice"] -ne 0 -and $s -and -not $s.StartsWith("UNKNOWN") -and $s -notmatch [regex]::Escape($targetSeller))
                    })
                    if ($targets.Count -eq 0) { throw "No eligible lost products with an enabled Minimum Cost rule right now." }
                } elseif ($targetType -eq "all_ruled") {
                    $targets = @($allMons | Where-Object { $null -ne $_["min_cost_price"] -and [double]$_["min_cost_price"] -gt 0 })
                    if ($targets.Count -eq 0) { throw "No products have a Minimum Cost rule configured yet." }
                } else {
                    throw "Invalid target"
                }

                $createdIds = @()
                foreach ($t in $targets) {
                    $mid = [int64]$t["id"]
                    $minCost = if ($null -ne $t["min_cost_price"]) { [double]$t["min_cost_price"] } else { 0 }
                    if ($minCost -le 0) {
                        if ($targets.Count -eq 1) { throw "Set a Minimum Cost Price rule first before running repricer." }
                        continue
                    }
                    $stepAmt = if ($null -ne $t["price_step"] -and [double]$t["price_step"] -gt 0) { [double]$t["price_step"] } else { $defaultStep }
                    $sku = [string]$t["sku"]
                    if (-not $sku) {
                        if ($targets.Count -eq 1) { throw "Product has no EMIS SKU linked." }
                        continue
                    }
                    $alreadyRunning = $false
                    foreach ($k in @($Global:DashRuns.Keys)) {
                        $lr = $Global:DashRuns[$k]
                        if ($lr["kind"] -eq "reprice" -and $lr["monitor_id"] -eq $mid -and @("queued","running","waiting","stopping") -contains $lr["status"]) {
                            $alreadyRunning = $true; break
                        }
                    }
                    if ($alreadyRunning) {
                        if ($targets.Count -eq 1) { throw "A repricing run is already active for $sku." }
                        continue
                    }

                    $chatId = if ($t["chat_id"]) { [int64]$t["chat_id"] } else { 5267118553L }
                    $title = if ($t["title"]) { [string]$t["title"] } else { $sku }
                    $sellerInit = [string]$t["seller"]
                    $lastCost = if ($null -ne $t["last_emis_cost"]) { [double]$t["last_emis_cost"] } else { $null }
                    $ts = Now-Ist
                    $nowUnix = Unix-Now
                    $runId = [DashSql]::SafeExec($dbPath, $ScratchDir, @"
INSERT INTO reprice_runs (source,kind,monitor_id,chat_id,sku,title,mode,dry_run,status,current_step,max_steps,progress_done,progress_total,start_cost,current_cost,target_cost,min_cost,step_amount,seller,last_message,stop_requested,started_at,updated_at,finished_at,started_ts,updated_ts)
VALUES ('web','reprice',?,?,?,?,?,?,'running',0,?,0,?,?,?,NULL,?,?,?,'Starting...',0,?,?,'',?,?)
"@, @($mid, $chatId, $sku, $title, $reqMode, $(if ($effDryRun) {1} else {0}), $maxSteps, $maxSteps, $lastCost, $lastCost, $minCost, $stepAmt, $sellerInit, $ts, $ts, $nowUnix, $nowUnix))

                    $logsList = [System.Collections.ArrayList]::Synchronized((New-Object System.Collections.ArrayList))
                    [void]$logsList.Add("[$ts] Started web reprice ($reqMode, dry_run=$effDryRun) for $sku | Min Rs $minCost | Step -Rs $stepAmt | Max $maxSteps")
                    $entry = [hashtable]::Synchronized(@{
                        id = $runId; source = "web"; kind = "reprice"; monitor_id = $mid; chat_id = $chatId
                        sku = $sku; title = $title; mode = $reqMode; dry_run = $effDryRun; status = "running"
                        current_step = 0; max_steps = $maxSteps; progress_done = 0; progress_total = $maxSteps
                        start_cost = $lastCost; current_cost = $lastCost; target_cost = $null; min_cost = $minCost; step_amount = $stepAmt
                        seller = $sellerInit; last_message = "Starting..."; stop_requested = $false
                        started_at = $ts; updated_at = $ts; finished_at = ""; wait_remaining_s = 0; current_item = $sku
                        checked = 0; changed = 0; errors = 0; logs = $logsList
                    })
                    $Global:DashRuns[[string]$runId] = $entry
                    $createdIds += $runId

                    $tClean = @{ id=$mid; chat_id=$chatId; url=[string]$t["url"]; sku=$sku; title=$title; min_cost=$minCost; step=$stepAmt }
                    $rs = [runspacefactory]::CreateRunspace()
                    $rs.Open()
                    $ps = [powershell]::Create()
                    $ps.Runspace = $rs
                    [void]$ps.AddScript({
                        param($entry, $t, $reqMode, $effDryRun, $maxSteps, $waitSec, $dbPath, $scratchDir, $envMap, $notifyTg, $targetSeller)
                        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                        function IstNow {
                            $ist = [TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
                            return [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $ist).ToString("dd-MMM-yyyy hh:mm tt 'IST'")
                        }
                        function UnixNow { return [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 }
                        function NormSku($s) { if (-not $s) { return "" }; return ([regex]::Replace($s.ToString().Replace([char]0x00A0, ' '), '\s+', ' ')).Trim().ToUpper() }
                        function CleanTxt($h) { if (-not $h) { return "" }; $x=[regex]::Replace($h,'<[^>]+>',' '); $x=[System.Net.WebUtility]::HtmlDecode($x).Replace([char]0x00A0,' '); return ([regex]::Replace($x,'\s+',' ')).Trim() }
                        function AddLog($m) {
                            $ts = (Get-Date).ToString("HH:mm:ss")
                            [void]$entry["logs"].Add("[$ts] $m")
                            while ($entry["logs"].Count -gt 80) { $entry["logs"].RemoveAt(0) }
                            $entry["last_message"] = $m
                            $entry["updated_at"] = (IstNow)
                        }
                        function SyncDb($statusVal) {
                            try {
                                $fin = if ($entry["finished_at"]) { [string]$entry["finished_at"] } else { "" }
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE reprice_runs SET status=?, current_step=?, progress_done=?, current_cost=?, target_cost=?, seller=?, last_message=?, finished_at=?, updated_at=?, updated_ts=? WHERE id=?", @(
                                    $statusVal, [int]$entry["current_step"], [int]$entry["progress_done"], $entry["current_cost"], $entry["target_cost"], [string]$entry["seller"], [string]$entry["last_message"], $fin, (IstNow), (UnixNow), [int64]$entry["id"]
                                ))
                            } catch {}
                        }
                        function AddAudit($statusVal, $oldC, $newC, $verC, $sBef, $sAft, $note) {
                            try {
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "INSERT INTO reprice_logs (monitor_id,chat_id,sku,old_cost_price,new_cost_price,verified_cost_price,seller_before,seller_after,dry_run,status,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", @(
                                    [int64]$t.id, [int64]$t.chat_id, $t.sku, $oldC, $newC, $verC, [string]$sBef, [string]$sAft, $(if ($effDryRun) {1} else {0}), $statusVal, $note, (IstNow)
                                ))
                            } catch {}
                        }
                        function SendTg($text) {
                            if (-not $notifyTg) { return }
                            $tok = $envMap["BOT_TOKEN"]
                            if (-not $tok -or $tok -eq "YOUR_TELEGRAM_BOT_TOKEN") { return }
                            try {
                                Add-Type -AssemblyName System.Web.Extensions -ErrorAction SilentlyContinue
                                $js = New-Object System.Web.Script.Serialization.JavaScriptSerializer
                                $bytes = [System.Text.Encoding]::UTF8.GetBytes($js.Serialize(@{ chat_id=[int64]$t.chat_id; text=$text; parse_mode="HTML"; disable_web_page_preview=$true }))
                                $null = Invoke-RestMethod -Uri "https://api.telegram.org/bot$tok/sendMessage" -Method Post -Body $bytes -ContentType "application/json; charset=utf-8" -TimeoutSec 12
                            } catch {}
                        }
                        function StopFlagged {
                            if ($entry["stop_requested"]) { return $true }
                            try {
                                $r = [DashSql]::SafeQuery($dbPath, $scratchDir, "SELECT stop_requested FROM reprice_runs WHERE id=?", @([int64]$entry["id"]))
                                if ($r.Count -gt 0 -and [int64]$r[0]["stop_requested"] -ne 0) { $entry["stop_requested"] = $true; return $true }
                            } catch {}
                            return $false
                        }
                        function FetchPdp($url) {
                            $clean = $url.Split('?')[0].Split('#')[0].TrimEnd('/')
                            $r = Invoke-WebRequest -Uri $clean -UseBasicParsing -TimeoutSec 20 -Headers @{ "User-Agent"="Mozilla/5.0 Chrome/124.0"; "Cache-Control"="no-cache" }
                            $h = $r.Content
                            $h1 = [regex]::Match($h, '(?is)<h1[^>]*>(.*?)</h1>')
                            $ttl = if ($h1.Success) { CleanTxt $h1.Groups[1].Value } else { $t.title }
                            $sm = [regex]::Match($h, '(?is)Sold\s*By\s*:\s*</span>\s*<button[^>]*>.*?<span[^>]*>([^<]+)</span>')
                            $sel = if ($sm.Success) { [System.Net.WebUtility]::HtmlDecode($sm.Groups[1].Value).Trim() } else { "UNKNOWN / NOT FOUND" }
                            $tx = CleanTxt ([regex]::Replace($h, '(?is)<script[^>]*>.*?</script>|<style[^>]*>.*?</style>', ' '))
                            $pm = [regex]::Match($tx, '\u20B9\s?[\d,]+')
                            $pr = if ($pm.Success) { $pm.Value.Replace(" ","") } else { "N/A" }
                            return @{ title=$ttl; seller=$sel; price=$pr }
                        }
                        function EmisLogin {
                            $base = ($envMap["EMIS_BASE_URL"]).TrimEnd("/")
                            if (-not $envMap["EMIS_EMAIL"] -or -not $envMap["EMIS_PASSWORD"]) { throw "EMIS credentials missing in .env" }
                            $sess = New-Object Microsoft.PowerShell.Commands.WebRequestSession
                            $lp = Invoke-WebRequest -Uri "$base/merchant_users/sign_in" -WebSession $sess -UseBasicParsing -TimeoutSec 20
                            if ($lp.Content -notmatch 'name="authenticity_token"\s+value="([^"]+)"') { throw "CSRF missing on sign_in" }
                            $tok = [System.Net.WebUtility]::HtmlDecode($Matches[1])
                            $lr = Invoke-WebRequest -Uri "$base/merchant_users/sign_in" -Method Post -Body @{ "utf8"=[char]0x2713; "authenticity_token"=$tok; "merchant_user[email]"=$envMap["EMIS_EMAIL"]; "merchant_user[password]"=$envMap["EMIS_PASSWORD"] } -WebSession $sess -UseBasicParsing -TimeoutSec 20 -MaximumRedirection 5
                            if ($lr.BaseResponse.ResponseUri.AbsoluteUri -match 'sign_in') { throw "EMIS login rejected" }
                            return @{ base=$base; sess=$sess }
                        }
                        function EmisGetSku($ctx, $skuWanted) {
                            $enc = [System.Uri]::EscapeDataString($skuWanted)
                            $w = NormSku $skuWanted
                            foreach ($pt in @("Electronics","Fashion")) {
                                $qUrl = "$($ctx.base)/merchants/product_list?utf8=%E2%9C%93&product_type=$pt&category_name=&brand_name=&sku=$enc&quantity_type=%3D&quantity_value="
                                $pr = Invoke-WebRequest -Uri $qUrl -WebSession $ctx.sess -UseBasicParsing -TimeoutSec 25
                                $html = $pr.Content
                                $tbodyM = [regex]::Match($html, '(?is)<table[^>]*id="datatable_products"[^>]*>.*?<tbody[^>]*>(.*?)</tbody>')
                                if (-not $tbodyM.Success) { continue }
                                $csrfM = [regex]::Match($html, '(?is)<form[^>]*id="priceUpdateForm"[^>]*>.*?name="authenticity_token"\s+value="([^"]+)"')
                                $csrf = if ($csrfM.Success) { [System.Net.WebUtility]::HtmlDecode($csrfM.Groups[1].Value) } else { "" }
                                $hits = @()
                                foreach ($rm in [regex]::Matches($tbodyM.Groups[1].Value, '(?is)<tr[^>]*>(.*?)</tr>')) {
                                    $tr = $rm.Groups[1].Value
                                    if ($tr -notmatch 'updatePriceModal') { continue }
                                    $tds = [regex]::Matches($tr, '(?is)<td[^>]*>(.*?)</td>')
                                    if ($tds.Count -lt 15) { continue }
                                    $skuM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-sku="([^"]*)"')
                                    $typeM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-type="([^"]*)"')
                                    $mrpM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-mrp="([^"]*)"')
                                    $priceM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-price="([^"]*)"')
                                    $costM = [regex]::Match($tr, 'href="#updatePriceModal"[^>]*data-cost-price="([^"]*)"')
                                    $qtyM = [regex]::Match($tr, 'href="#updateQuantityModal"[^>]*data-quantity="([^"]*)"')
                                    $rowSku = if ($skuM.Success) { CleanTxt $skuM.Groups[1].Value } else { CleanTxt $tds[4].Groups[1].Value }
                                    if ((NormSku $rowSku) -eq $w) {
                                        $hits += @{
                                            sku=$rowSku; product_master_type=$(if ($typeM.Success) {CleanTxt $typeM.Groups[1].Value} else {"product_master_merchant"})
                                            mrp=$(if ($mrpM.Success) {CleanTxt $mrpM.Groups[1].Value} else {CleanTxt $tds[5].Groups[1].Value})
                                            selling_price=$(if ($priceM.Success) {CleanTxt $priceM.Groups[1].Value} else {CleanTxt $tds[6].Groups[1].Value})
                                            cost_price=$(if ($costM.Success) {CleanTxt $costM.Groups[1].Value} else {CleanTxt $tds[7].Groups[1].Value})
                                            buybox_cost=$(CleanTxt $tds[8].Groups[1].Value)
                                            quantity=$(if ($qtyM.Success) {CleanTxt $qtyM.Groups[1].Value} else {CleanTxt $tds[9].Groups[1].Value})
                                            stock_status=$(CleanTxt $tds[12].Groups[1].Value)
                                            csrf=$csrf
                                        }
                                    }
                                }
                                if ($hits.Count -gt 1) { throw "Ambiguous SKU '$skuWanted': $($hits.Count) rows" }
                                if ($hits.Count -eq 1) { return $hits[0] }
                            }
                            throw "SKU '$skuWanted' not found on EMIS"
                        }

                        $lastSeller = ""
                        $ctx = $null
                        try {
                            $ctx = EmisLogin
                            for ($stepIdx = 1; $stepIdx -le $maxSteps; $stepIdx++) {
                                if (StopFlagged) {
                                    $entry["status"] = "stopped"; $entry["finished_at"] = IstNow
                                    AddLog "Stopped by user before step $stepIdx."
                                    AddAudit "STOPPED" $entry["current_cost"] $null $null $lastSeller "" "Stopped by user"
                                    SyncDb "stopped"
                                    return
                                }
                                $entry["current_step"] = $stepIdx
                                $entry["status"] = "running"
                                $entry["wait_remaining_s"] = 0
                                AddLog "Step $stepIdx/${maxSteps}: Checking live Snapmint Buy Box..."
                                SyncDb "running"

                                $pdp = FetchPdp $t.url
                                $seller = $pdp.seller
                                $lastSeller = $seller
                                $entry["seller"] = $seller
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET title=?, seller=?, price=?, last_checked=?, last_error='' WHERE id=?", @($pdp.title, $seller, $pdp.price, (IstNow), [int64]$t.id))
                                AddLog "Buy Box: $seller ($($pdp.price))"

                                $isWinning = $seller.ToUpper() -match [regex]::Escape($targetSeller)
                                $isUnknown = (-not $seller) -or $seller.ToUpper().StartsWith("UNKNOWN")

                                if ($isWinning -and $reqMode -ne "dry") {
                                    $entry["status"] = "won"; $entry["progress_done"] = $stepIdx; $entry["finished_at"] = IstNow
                                    AddLog "BUY BOX WON ($seller) — stopped repricing."
                                    AddAudit "WON" $entry["current_cost"] $null $null $seller $seller "Buy Box won (web runner)"
                                    SyncDb "won"
                                    SendTg "🎉 <b>BUY BOX WON!</b>`nSKU: <code>$($t.sku)</code>`nSold By: <b>$seller</b> ($($pdp.price))"
                                    return
                                }
                                if ($isUnknown -and $reqMode -ne "dry") {
                                    $entry["status"] = "error"; $entry["finished_at"] = IstNow
                                    AddLog "Stopped for safety: seller returned $seller"
                                    AddAudit "ERROR" $entry["current_cost"] $null $null $seller "" "Seller returned UNKNOWN"
                                    SyncDb "error"
                                    return
                                }

                                AddLog "Step $stepIdx/${maxSteps}: Checking live EMIS stock & cost price..."
                                $prod = EmisGetSku $ctx $t.sku
                                $liveCost = [double]$prod.cost_price
                                $qtyVal = 0; [void][int]::TryParse($prod.quantity, [ref]$qtyVal)
                                $stockLow = ($prod.stock_status).ToLower()
                                $inStock = (-not ($stockLow -match 'out of stock|unavailable|sold out')) -and ($qtyVal -gt 0)
                                $entry["current_cost"] = $liveCost
                                if ($null -eq $entry["start_cost"]) { $entry["start_cost"] = $liveCost }
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET last_emis_cost=?, last_emis_qty=?, last_emis_stock=?, last_emis_buybox_cost=?, last_emis_checked=? WHERE id=?", @($liveCost, $qtyVal, $prod.stock_status, $prod.buybox_cost, (IstNow), [int64]$t.id))
                                AddLog "EMIS: $($prod.stock_status) (Qty $qtyVal) | Cost Rs $liveCost | Min Floor Rs $($t.min_cost)"

                                if (-not $inStock) {
                                    $entry["status"] = "skipped_oos"; $entry["finished_at"] = IstNow
                                    AddLog "Blocked: Out Of Stock (Qty $qtyVal). Zero price change."
                                    AddAudit "SKIPPED_OOS" $liveCost $null $liveCost $seller "" "Out of stock (web runner)"
                                    SyncDb "skipped_oos"
                                    return
                                }
                                if ($liveCost -le $t.min_cost + 0.001) {
                                    $entry["status"] = "min_reached"; $entry["finished_at"] = IstNow
                                    AddLog "Minimum Cost Floor reached (Rs $liveCost <= Rs $($t.min_cost)). Stopped."
                                    AddAudit "MIN_REACHED" $liveCost $null $liveCost $seller "" "Reached minimum floor (web runner)"
                                    SyncDb "min_reached"
                                    return
                                }

                                $nextCost = [Math]::Round($liveCost - $t.step, 2)
                                if ($nextCost -lt $t.min_cost) { $nextCost = [Math]::Round($t.min_cost, 2) }
                                $nextStr = if ([Math]::Abs($nextCost - [Math]::Round($nextCost)) -lt 0.001) { [string][int64][Math]::Round($nextCost) } else { [string]$nextCost }
                                $stepsLeft = [Math]::Max(1, [int][Math]::Ceiling(($liveCost - $t.min_cost) / $t.step))
                                $entry["target_cost"] = $nextCost

                                if (StopFlagged) {
                                    $entry["status"] = "stopped"; $entry["finished_at"] = IstNow
                                    AddLog "Stopped before price update."
                                    AddAudit "STOPPED" $liveCost $null $liveCost $seller "" "Stopped before POST"
                                    SyncDb "stopped"
                                    return
                                }

                                if ($effDryRun) {
                                    $winNote = if ($isWinning) { " (Already winning Buy Box — live loop stays paused.)" } else { "" }
                                    $msg = "DRY RUN OK: Rs $liveCost -> would set Rs $nextStr ($stepsLeft steps to floor Rs $($t.min_cost))$winNote"
                                    $entry["progress_done"] = $maxSteps; $entry["finished_at"] = IstNow
                                    AddLog $msg
                                    AddAudit "DRY_RUN" $liveCost $nextCost $liveCost $seller "" $msg
                                    SyncDb "completed"
                                    $entry["status"] = "completed"
                                    SendTg "🧪 <b>DRY RUN Complete (Web)</b>`nSKU: <code>$($t.sku)</code>`n$msg"
                                    return
                                }

                                # LIVE update
                                if (-not $prod.csrf) { throw "Missing CSRF token on EMIS product page" }
                                AddLog "LIVE POST: Updating $($t.sku) Rs $liveCost -> Rs $nextStr ..."
                                $boundary = "----WexpoWebRun" + [guid]::NewGuid().ToString("N")
                                $fields = [ordered]@{ "utf8"=[char]0x2713; "authenticity_token"=$prod.csrf; "type"=$prod.product_master_type; "sku"=$prod.sku; "mrp"=$prod.mrp; "price"=$prod.selling_price; "cost_price"=$nextStr }
                                $sb = New-Object System.Text.StringBuilder
                                foreach ($k in $fields.Keys) { [void]$sb.Append("--$boundary`r`nContent-Disposition: form-data; name=`"$k`"`r`n`r`n$($fields[$k])`r`n") }
                                [void]$sb.Append("--$boundary--`r`n")
                                $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($sb.ToString())
                                $null = Invoke-WebRequest -Uri "$($ctx.base)/merchants/update_price" -Method Post -Body $bodyBytes -ContentType "multipart/form-data; boundary=$boundary" -WebSession $ctx.sess -UseBasicParsing -TimeoutSec 25 -MaximumRedirection 5

                                $ver = EmisGetSku $ctx $prod.sku
                                $verCost = [double]$ver.cost_price
                                if ([Math]::Abs($verCost - $nextCost) -gt 0.01) {
                                    throw "Verification mismatch: expected Rs $nextStr, found Rs $verCost"
                                }
                                $entry["current_cost"] = $verCost
                                $entry["progress_done"] = $stepIdx
                                [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET last_emis_cost=?, last_emis_checked=? WHERE id=?", @($verCost, (IstNow), [int64]$t.id))
                                AddLog "Verified EMIS cost Rs $liveCost -> Rs $verCost!"
                                AddAudit "UPDATED" $liveCost $nextCost $verCost $seller "" "Web LIVE step $stepIdx/$maxSteps verified"
                                SendTg "📉 <b>Cost Updated ($stepIdx/$maxSteps, Web)</b>`nSKU: <code>$($t.sku)</code>`nRs $liveCost → <b>Rs $verCost</b> (Floor Rs $($t.min_cost))"

                                $entry["status"] = "waiting"
                                for ($rem = $waitSec; $rem -gt 0; $rem--) {
                                    $entry["wait_remaining_s"] = $rem
                                    $entry["last_message"] = "Step $stepIdx/$maxSteps done (Rs $verCost). Waiting ${rem}s to re-check Buy Box..."
                                    if ($rem -eq $waitSec) { SyncDb "waiting" }
                                    if ($rem % 2 -eq 0 -and (StopFlagged)) {
                                        $entry["wait_remaining_s"] = 0
                                        $entry["status"] = "stopped"; $entry["finished_at"] = IstNow
                                        AddLog "Stopped by user during wait. Last cost: Rs $verCost"
                                        AddAudit "STOPPED" $verCost $null $verCost $seller "" "Stopped during wait"
                                        SyncDb "stopped"
                                        return
                                    }
                                    Start-Sleep -Seconds 1
                                }
                                $entry["wait_remaining_s"] = 0
                            }

                            # Final Buy Box check after loop / single-step
                            $fp = FetchPdp $t.url
                            $lastSeller = $fp.seller
                            $entry["seller"] = $lastSeller
                            [void][DashSql]::SafeExec($dbPath, $scratchDir, "UPDATE buybox_monitors SET title=?, seller=?, price=?, last_checked=?, last_error='' WHERE id=?", @($fp.title, $lastSeller, $fp.price, (IstNow), [int64]$t.id))
                            if ($lastSeller.ToUpper() -match [regex]::Escape($targetSeller)) {
                                $entry["status"] = "won"; $entry["finished_at"] = IstNow
                                AddLog "BUY BOX WON after final check ($lastSeller)!"
                                AddAudit "WON" $entry["current_cost"] $null $entry["current_cost"] "" $lastSeller "Won after final check (web)"
                                SyncDb "won"
                                SendTg "🎉 <b>BUY BOX WON!</b>`nSKU: <code>$($t.sku)</code>`nSold By: <b>$lastSeller</b>"
                            } elseif ($reqMode -eq "once") {
                                $entry["status"] = "completed"; $entry["finished_at"] = IstNow
                                AddLog "Single-step complete. Buy Box now: $lastSeller"
                                SyncDb "completed"
                            } else {
                                $entry["status"] = "max_steps"; $entry["finished_at"] = IstNow
                                AddLog "Max steps ($maxSteps) reached. Buy Box still: $lastSeller"
                                AddAudit "MAX_STEPS" $entry["current_cost"] $null $entry["current_cost"] $lastSeller "" "Reached max steps ($maxSteps)"
                                SyncDb "max_steps"
                            }
                        } catch {
                            $err = $_.Exception.Message
                            $entry["status"] = "failed"; $entry["wait_remaining_s"] = 0; $entry["finished_at"] = IstNow
                            AddLog "FAILED: $err"
                            AddAudit "FAILED" $entry["current_cost"] $entry["target_cost"] $null $lastSeller "" $err
                            SyncDb "failed"
                            SendTg "❌ <b>Web Reprice Failed</b>`nSKU: <code>$($t.sku)</code>`n$err"
                        }
                    }).AddArgument($entry).AddArgument($tClean).AddArgument($reqMode).AddArgument($effDryRun).AddArgument($maxSteps).AddArgument($waitSec).AddArgument($dbPath).AddArgument($ScratchDir).AddArgument($envMap).AddArgument($notifyTg).AddArgument($targetSeller)
                    $null = $ps.BeginInvoke()
                }
                if ($createdIds.Count -eq 0) { throw "No runs started (missing SKU/rule or already running)." }
                Send-Json $resp @{ ok = $true; run_ids = $createdIds; dry_run = $effDryRun; message = "Started $($createdIds.Count) $(if ($effDryRun) {'DRY-RUN'} else {'LIVE'}) run(s)." }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/reprice/send-prompt") {
                $b = Read-JsonBody $req
                $envMap = Read-EnvMap
                if (-not $envMap["BOT_TOKEN"] -or $envMap["BOT_TOKEN"] -eq "YOUR_TELEGRAM_BOT_TOKEN") { throw "BOT_TOKEN not configured in .env" }
                $mid = [int64]$b.monitor_id
                $dbPath = Get-DbPath
                $rows = @([DashSql]::SafeQuery($dbPath, $ScratchDir, "SELECT * FROM buybox_monitors WHERE id=?", @($mid)))
                if ($rows.Count -eq 0) { throw "Monitor #$mid not found. Save a rule first." }
                $mon = $rows[0]
                $sku = [string]$mon["sku"]
                $minCost = if ($null -ne $mon["min_cost_price"]) { [double]$mon["min_cost_price"] } else { 0 }
                $stepAmt = if ($null -ne $mon["price_step"] -and [double]$mon["price_step"] -gt 0) { [double]$mon["price_step"] } else { $(if ($envMap["DEFAULT_PRICE_STEP"]) {[double]$envMap["DEFAULT_PRICE_STEP"]} else {100}) }
                if (-not $sku) { throw "No SKU linked to monitor #$mid" }
                if ($minCost -le 0) { throw "Set a Minimum Cost Price rule first" }
                $targetSeller = if ($envMap["TARGET_SELLER"]) { $envMap["TARGET_SELLER"].ToUpper() } else { "WEXPO TECHNOLOGIES" }
                $pdp = Fetch-SnapmintPdp ([string]$mon["url"])
                if ($pdp.seller.ToUpper() -match [regex]::Escape($targetSeller)) { throw "Already winning Buy Box ($($pdp.seller)). Use Dry-Run Preview to test safely." }
                if ($pdp.seller.ToUpper().StartsWith("UNKNOWN")) { throw "Snapmint seller returned UNKNOWN — cannot send permission card." }
                $res = Fetch-EmisBySku $envMap $sku
                $prod = $res.prod
                $qtyVal = 0; [void][int]::TryParse($prod.quantity, [ref]$qtyVal)
                if (($prod.stock_status).ToLower() -match 'out of stock|unavailable|sold out' -or $qtyVal -le 0) { throw "Blocked: product is Out Of Stock (Qty $qtyVal)" }
                $liveCost = [double]$prod.cost_price
                if ($liveCost -le $minCost + 0.001) { throw "Already at/below Minimum Cost Floor (Rs $liveCost <= Rs $minCost)" }
                $nextCost = [Math]::Max($minCost, [Math]::Round($liveCost - $stepAmt, 2))
                $stepsLeft = [Math]::Max(1, [int][Math]::Ceiling(($liveCost - $minCost) / $stepAmt))
                $envDry = Parse-Bool $envMap["AUTO_REPRICE_DRY_RUN"] $true
                $chatId = [int64]$mon["chat_id"]
                $ts = Now-Ist
                $nowUnix = Unix-Now
                $maxStepsReq = if ($b.max_steps) { [Math]::Max(1, [Math]::Min(20, [int]$b.max_steps)) } else { $(if ($envMap["MAX_REPRICE_STEPS"]) {[int]$envMap["MAX_REPRICE_STEPS"]} else {20}) }

                $appId = [DashSql]::SafeExec($dbPath, $ScratchDir, "INSERT INTO reprice_approvals (monitor_id,chat_id,sku,seller_at_prompt,start_cost_price,min_cost_price,step_amount,status,mode,created_at_ts,created_at,decided_at) VALUES (?,?,?,?,?,?,?,'pending','',?,?,'')", @(
                    $mid, $chatId, $prod.sku, $pdp.seller, $liveCost, $minCost, $stepAmt, $nowUnix, $ts
                ))
                $modeBadge = if ($envDry) { "🧪 <b>DRY RUN MODE</b> (no real EMIS change)" } else { "⚠️ <b>LIVE MODE</b> (will update EMIS!)" }
                $text = "🕒 $ts`n`n🔐 <b>PRICE LOWERING PERMISSION (from Website)</b>`n$modeBadge`n`n📦 <b>$($prod.title)</b>`n🏷️ SKU: <code>$($prod.sku)</code> [#$mid]`n🏪 Current Buy Box: <b>$($pdp.seller)</b>`n📦 Stock: <b>$($prod.stock_status)</b> (Qty: $qtyVal)`n💰 Live Cost: <code>Rs $liveCost</code> → Next: <code>Rs $nextCost</code>`n🛡️ Min Floor: <code>Rs $minCost</code> | Step: <code>-Rs $stepAmt</code> ($stepsLeft steps to floor)`n`nApprove to run in Telegram bot?"
                $kb = @{
                    inline_keyboard = @(
                        @(@{ text = $(if ($envDry) {"🧪 Test Loop ($maxStepsReq max, Dry-Run)"} else {"✅ Start Lowering (-Rs $stepAmt/step)"}); callback_data = "reprice_go:${appId}:loop:${maxStepsReq}" }),
                        @(
                            @{ text = $(if ($envDry) {"🧪 Dry-Run 1 Step"} else {"📉 Lower Once (-Rs $stepAmt)"}); callback_data = "reprice_go:${appId}:once" },
                            @{ text = "❌ Skip"; callback_data = "reprice_no:${appId}" }
                        )
                    )
                }
                $tgRes = Send-TelegramApi $envMap $chatId $text $kb
                if ($tgRes -and $tgRes.result -and $tgRes.result.message_id) {
                    [void][DashSql]::SafeExec($dbPath, $ScratchDir, "UPDATE reprice_approvals SET message_id=? WHERE id=?", @([int64]$tgRes.result.message_id, $appId))
                }
                Send-Json $resp @{ ok = $true; approval_id = $appId; message = "Permission card #$appId sent to Telegram chat $chatId!" }
                continue
            }

            if ($req.HttpMethod -eq "GET" -and $path -eq "/api/export-csv") {
                $state = Build-StatePayload
                $sb = New-Object System.Text.StringBuilder
                [void]$sb.AppendLine("SKU,Title,Category,Brand,Stock,Qty,MRP,SellingPrice,CostPrice,MinCostFloor,BuyboxCost,Tracked,Seller,HSN,GST,URL,ImageURL")
                foreach ($p in $state.products) {
                    $vals = @($p.sku,$p.title,$p.category,$p.brand,$p.stock_status,$p.quantity,$p.mrp,$p.selling_price,$p.cost_price,$p.min_cost_price,$p.buybox_cost,$p.tracked,$p.seller,$p.hsn_code,$p.gst,$p.url,$p.image_url) | ForEach-Object {
                        '"' + (([string]$_) -replace '"','""') + '"'
                    }
                    [void]$sb.AppendLine(($vals -join ','))
                }
                $bytes = [System.Text.Encoding]::UTF8.GetPreamble() + [System.Text.Encoding]::UTF8.GetBytes($sb.ToString())
                $resp.StatusCode = 200
                $resp.ContentType = "text/csv; charset=utf-8"
                $resp.Headers["Content-Disposition"] = 'attachment; filename="Wexpo_Snapmint_Catalog.csv"'
                $resp.ContentLength64 = $bytes.Length
                $resp.OutputStream.Write($bytes, 0, $bytes.Length)
                $resp.Close()
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/rule") {
                $b = Read-JsonBody $req
                $minCost = [double]$b.min_cost_price
                $step = if ($b.price_step) { [double]$b.price_step } else { 100.0 }
                $auto = if ($null -ne $b.auto_reprice) { [bool]$b.auto_reprice } else { $true }
                if ($minCost -le 0 -or $step -le 0) { throw "Min cost and step must be positive numbers" }
                $chatId = if ($b.chat_id) { [int64]$b.chat_id } else { 5267118553L }
                $url = Norm-Url $b.url
                $sku = [string]$b.sku
                $title = [string]$b.title

                Invoke-DbWrite {
                    param($wdb)
                    if ($b.monitor_id) {
                        [void][DashSql]::Exec($wdb, "UPDATE buybox_monitors SET min_cost_price=?, price_step=?, auto_reprice=?, last_prompt_seller='' WHERE id=?", @($minCost, $step, $auto, [int64]$b.monitor_id))
                    } else {
                        if (-not $url) { throw "Product URL is required to track & save a rule" }
                        $ex = [DashSql]::Query($wdb, "SELECT id FROM buybox_monitors WHERE chat_id=? AND url=?", @($chatId, $url))
                        if ($ex.Count -gt 0) {
                            [void][DashSql]::Exec($wdb, "UPDATE buybox_monitors SET sku=?, min_cost_price=?, price_step=?, auto_reprice=?, last_prompt_seller='' WHERE id=?", @($sku, $minCost, $step, $auto, [int64]$ex[0]["id"]))
                        } else {
                            $ts = Now-Ist
                            [void][DashSql]::Exec($wdb, "INSERT INTO buybox_monitors (chat_id,url,sku,title,seller,price,last_checked,last_error,created_at,min_cost_price,price_step,auto_reprice) VALUES (?,?,?,?,'UNKNOWN','N/A','','',?,?,?,?)", @($chatId, $url, $sku, $title, $ts, $minCost, $step, $auto))
                        }
                    }
                } | Out-Null
                Send-Json $resp @{ ok = $true }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/monitor/add") {
                $b = Read-JsonBody $req
                $url = Norm-Url $b.url
                if ($url -notmatch '^https?://(?:www\.)?snapmint\.com/p/') { throw "Enter a valid https://snapmint.com/p/... product URL" }
                $chatId = [int64]$b.chat_id
                $sku = [string]$b.sku
                $title = ""
                $seller = "UNKNOWN"
                $price = "N/A"
                try {
                    $pdp = Fetch-SnapmintPdp $url
                    $title = $pdp.title; $seller = $pdp.seller; $price = $pdp.price
                    if ($pdp.image_url) {
                        $imgs = Read-ImageCache
                        $imgs[$url.ToLower()] = $pdp.image_url
                        Save-ImageCache $imgs
                    }
                } catch {}
                if (-not $sku) {
                    $cat = Read-Catalog
                    $hit = $cat.items | Where-Object { (Norm-Url $_.url).ToLower() -eq $url.ToLower() } | Select-Object -First 1
                    if ($hit) { $sku = $hit.sku; if (-not $title) { $title = $hit.title } }
                }
                $minCost = if ($b.min_cost_price) { [double]$b.min_cost_price } else { $null }
                $step = if ($b.price_step) { [double]$b.price_step } else { 100.0 }
                $auto = ($null -ne $minCost)
                Invoke-DbWrite {
                    param($wdb)
                    $ts = Now-Ist
                    $ex = [DashSql]::Query($wdb, "SELECT id FROM buybox_monitors WHERE chat_id=? AND url=?", @($chatId, $url))
                    if ($ex.Count -gt 0) {
                        [void][DashSql]::Exec($wdb, "UPDATE buybox_monitors SET sku=?, title=?, seller=?, price=?, last_checked=?, min_cost_price=COALESCE(?,min_cost_price), price_step=?, auto_reprice=CASE WHEN ? IS NOT NULL THEN 1 ELSE auto_reprice END WHERE id=?", @($sku, $title, $seller, $price, $ts, $minCost, $step, $minCost, [int64]$ex[0]["id"]))
                    } else {
                        [void][DashSql]::Exec($wdb, "INSERT INTO buybox_monitors (chat_id,url,sku,title,seller,price,last_checked,last_error,created_at,min_cost_price,price_step,auto_reprice) VALUES (?,?,?,?,?,?,?,'',?,?,?,?)", @($chatId, $url, $sku, $title, $seller, $price, $ts, $ts, $minCost, $step, $auto))
                    }
                } | Out-Null
                Send-Json $resp @{ ok = $true; seller = $seller; sku = $sku }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/monitor/delete") {
                $b = Read-JsonBody $req
                Invoke-DbWrite {
                    param($wdb)
                    [void][DashSql]::Exec($wdb, "DELETE FROM buybox_monitors WHERE id=? AND chat_id=?", @([int64]$b.monitor_id, [int64]$b.chat_id))
                } | Out-Null
                Send-Json $resp @{ ok = $true }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/users/allow") {
                $b = Read-JsonBody $req
                $uid = [int64]$b.chat_id
                $label = [string]$b.label
                Invoke-DbWrite {
                    param($wdb)
                    $ex = [DashSql]::Query($wdb, "SELECT chat_id FROM authorized_users WHERE chat_id=?", @($uid))
                    if ($ex.Count -gt 0) {
                        [void][DashSql]::Exec($wdb, "UPDATE authorized_users SET label=? WHERE chat_id=?", @($label, $uid))
                    } else {
                        [void][DashSql]::Exec($wdb, "INSERT INTO authorized_users (chat_id,label,added_by,added_at) VALUES (?,?,?,?)", @($uid, $label, 842060047L, (Now-Ist)))
                    }
                } | Out-Null
                Send-Json $resp @{ ok = $true }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/users/revoke") {
                $b = Read-JsonBody $req
                $uid = [int64]$b.chat_id
                $envMap = Read-EnvMap
                $admins = Parse-IntList $envMap["ADMIN_CHAT_IDS"]
                if ($admins -contains $uid) { throw "Cannot revoke an Admin Chat ID" }
                Invoke-DbWrite {
                    param($wdb)
                    [void][DashSql]::Exec($wdb, "DELETE FROM authorized_users WHERE chat_id=?", @($uid))
                } | Out-Null
                Send-Json $resp @{ ok = $true }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/refresh-pdp") {
                $b = Read-JsonBody $req
                $pdp = Fetch-SnapmintPdp $b.url
                if ($pdp.image_url) {
                    $imgs = Read-ImageCache
                    $imgs[$pdp.url.ToLower()] = $pdp.image_url
                    Save-ImageCache $imgs
                }
                if ($b.monitor_id) {
                    Invoke-DbWrite {
                        param($wdb)
                        [void][DashSql]::Exec($wdb, "UPDATE buybox_monitors SET title=?, seller=?, price=?, last_checked=?, last_error='' WHERE id=?", @($pdp.title, $pdp.seller, $pdp.price, (Now-Ist), [int64]$b.monitor_id))
                    } | Out-Null
                }
                Send-Json $resp @{ ok = $true; title = $pdp.title; seller = $pdp.seller; price = $pdp.price; image_url = $pdp.image_url }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/refresh-emis") {
                $b = Read-JsonBody $req
                $envMap = Read-EnvMap
                $res = Fetch-EmisBySku $envMap ([string]$b.sku)
                $prod = $res.prod
                $cat = Read-Catalog
                $imgs = Read-ImageCache
                $nu = (Norm-Url $prod.url).ToLower()
                if ($nu -and $imgs.ContainsKey($nu)) { $prod.image_url = $imgs[$nu] }
                $updated = $false
                foreach ($item in $cat.items) {
                    if ((Norm-Sku $item.sku) -eq (Norm-Sku $prod.sku)) {
                        $item.mrp = $prod.mrp
                        $item.selling_price = $prod.selling_price
                        $item.cost_price = $prod.cost_price
                        $item.buybox_cost = $prod.buybox_cost
                        $item.quantity = $prod.quantity
                        $item.stock_status = $prod.stock_status
                        $item.dimensions = $prod.dimensions
                        $item.weight = $prod.weight
                        $item.hsn_code = $prod.hsn_code
                        $item.gst = $prod.gst
                        $updated = $true
                        break
                    }
                }
                if (-not $updated) {
                    $cleanProd = $prod | Select-Object * -ExcludeProperty csrf
                    $cat.items = @($cat.items) + @($cleanProd)
                }
                $cat.items | ConvertTo-Json -Depth 4 | Set-Content $CatalogPath -Encoding UTF8
                Send-Json $resp @{ ok = $true; product = ($prod | Select-Object * -ExcludeProperty csrf) }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/sync-emis") {
                $envMap = Read-EnvMap
                $ctx = Emis-Login $envMap
                $imgs = Read-ImageCache
                $newList = New-Object System.Collections.Generic.List[object]
                $seen = @{}
                for ($pg = 1; $pg -le 120; $pg++) {
                    $qUrl = "$($ctx.base)/merchants/product_list?utf8=%E2%9C%93&product_type=Electronics&category_name=&brand_name=&sku=&quantity_type=%3D&quantity_value=&page=$pg"
                    $pr = Invoke-WebRequest -Uri $qUrl -WebSession $ctx.sess -UseBasicParsing -TimeoutSec 25
                    $rows = Parse-EmisRows $pr.Content "Electronics"
                    if ($rows.Count -eq 0) { break }
                    foreach ($row in $rows) {
                        $dk = "$($row.product_type)|$($row.sku)|$($row.url)"
                        if ($seen.ContainsKey($dk)) { continue }
                        $seen[$dk] = $true
                        $nu = (Norm-Url $row.url).ToLower()
                        if ($nu -and $imgs.ContainsKey($nu)) { $row.image_url = $imgs[$nu] }
                        $newList.Add(($row | Select-Object * -ExcludeProperty csrf))
                    }
                }
                $newList | ConvertTo-Json -Depth 4 | Set-Content $CatalogPath -Encoding UTF8
                Send-Json $resp @{ ok = $true; count = $newList.Count }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/fetch-images") {
                $b = Read-JsonBody $req
                $limit = if ($b.limit) { [Math]::Min(120, [Math]::Max(1, [int]$b.limit)) } else { 60 }
                $cat = Read-Catalog
                $imgs = Read-ImageCache
                $todo = @()
                $seen = @{}
                foreach ($p in $cat.items) {
                    $nu = Norm-Url $p.url
                    $key = $nu.ToLower()
                    if ($nu -match '^https://snapmint\.com/p/' -and -not $imgs.ContainsKey($key) -and -not $seen.ContainsKey($key)) {
                        $seen[$key] = $true
                        $todo += $nu
                    }
                    if ($todo.Count -ge $limit) { break }
                }
                $fetched = 0
                if ($todo.Count -gt 0) {
                    $pool = [runspacefactory]::CreateRunspacePool(1, 10)
                    $pool.Open()
                    $jobs = @()
                    $sb = {
                        param($url)
                        try {
                            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                            $rq = [System.Net.HttpWebRequest]::Create($url)
                            $rq.UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36"
                            $rq.Timeout = 10000
                            $rp = $rq.GetResponse()
                            $sr = New-Object System.IO.StreamReader($rp.GetResponseStream())
                            $h = $sr.ReadToEnd(); $sr.Close(); $rp.Close()
                            $m = [regex]::Match($h, 'https://images\.snapmint\.com/product_assets/images/[^"''\s<>\\]+/(?:thumb|large|original)/[^"''\s<>\\]+')
                            if ($m.Success) { return @{ url = $url; img = ($m.Value -replace '/(?:large|original)/','/thumb/') } }
                        } catch {}
                        return @{ url = $url; img = "" }
                    }
                    foreach ($u in $todo) {
                        $ps = [powershell]::Create().AddScript($sb).AddArgument($u)
                        $ps.RunspacePool = $pool
                        $jobs += [PSCustomObject]@{ ps = $ps; ar = $ps.BeginInvoke() }
                    }
                    foreach ($j in $jobs) {
                        $r = $j.ps.EndInvoke($j.ar)
                        $j.ps.Dispose()
                        if ($r -and $r.img) { $imgs[$r.url.ToLower()] = $r.img; $fetched++ }
                    }
                    $pool.Close(); $pool.Dispose()
                    Save-ImageCache $imgs
                    foreach ($p in $cat.items) {
                        $k = (Norm-Url $p.url).ToLower()
                        if ($imgs.ContainsKey($k)) { $p.image_url = $imgs[$k] }
                    }
                    $cat.items | ConvertTo-Json -Depth 4 | Set-Content $CatalogPath -Encoding UTF8
                }
                Send-Json $resp @{ ok = $true; checked = $todo.Count; fetched = $fetched; total_cached = $imgs.Count }
                continue
            }

            if ($req.HttpMethod -eq "POST" -and $path -eq "/api/lower-cost") {
                $b = Read-JsonBody $req
                $envMap = Read-EnvMap
                $dryRun = Parse-Bool $envMap["AUTO_REPRICE_DRY_RUN"] $true
                $sku = [string]$b.sku
                $targetCost = [double]$b.target_cost
                $minCost = [double]$b.min_cost_price
                $expectedCost = if ($b.expected_current_cost) { [double]$b.expected_current_cost } else { $null }
                $res = Fetch-EmisBySku $envMap $sku
                $prod = $res.prod
                $statusLow = ($prod.stock_status).ToLower()
                $qtyVal = 0; [void][int]::TryParse($prod.quantity, [ref]$qtyVal)
                if ($statusLow -match 'out of stock|unavailable|sold out' -or $qtyVal -le 0) {
                    throw "Blocked: product is Out Of Stock (Qty $qtyVal)"
                }
                $liveCost = [double]$prod.cost_price
                if ($null -ne $expectedCost -and [Math]::Abs($liveCost - $expectedCost) -gt 0.01) {
                    throw "Blocked: live EMIS cost changed to Rs $liveCost (refresh first)"
                }
                if ($targetCost -lt $minCost -or $targetCost -le 0) {
                    throw "Blocked: target Rs $targetCost is below minimum floor Rs $minCost"
                }
                if ($targetCost -ge $liveCost) {
                    throw "Blocked: target Rs $targetCost is not lower than live cost Rs $liveCost"
                }
                $targetStr = if ([Math]::Abs($targetCost - [Math]::Round($targetCost)) -lt 0.001) { [string][int64][Math]::Round($targetCost) } else { [string][Math]::Round($targetCost, 2) }

                if ($dryRun) {
                    $note = "Dashboard DRY RUN: would set cost_price=$targetStr (from Rs $liveCost)"
                    if ($b.monitor_id) {
                        Invoke-DbWrite {
                            param($wdb)
                            [void][DashSql]::Exec($wdb, "INSERT INTO reprice_logs (monitor_id,chat_id,sku,old_cost_price,new_cost_price,verified_cost_price,seller_before,seller_after,dry_run,status,note,created_at) VALUES (?,?,?,?,?,?,'','',1,'DRY_RUN',?,?)", @([int64]$b.monitor_id, [int64]$b.chat_id, $prod.sku, $liveCost, $targetCost, $liveCost, $note, (Now-Ist)))
                        } | Out-Null
                    }
                    Send-Json $resp @{ ok = $true; dry_run = $true; message = "DRY RUN complete: would lower $($prod.sku) from Rs $liveCost -> Rs $targetStr (zero real change sent)." }
                    continue
                }

                # LIVE POST /merchants/update_price (only runs when AUTO_REPRICE_DRY_RUN=false in .env)
                if (-not $prod.csrf) { throw "Missing CSRF token on EMIS product page" }
                $postUrl = "$($res.ctx.base)/merchants/update_price"
                $boundary = "----WexpoSnapmint" + [guid]::NewGuid().ToString("N")
                $fields = [ordered]@{
                    "utf8" = [char]0x2713
                    "authenticity_token" = $prod.csrf
                    "type" = $prod.product_master_type
                    "sku" = $prod.sku
                    "mrp" = $prod.mrp
                    "price" = $prod.selling_price
                    "cost_price" = $targetStr
                }
                $sb = New-Object System.Text.StringBuilder
                foreach ($k in $fields.Keys) {
                    [void]$sb.Append("--$boundary`r`n")
                    [void]$sb.Append("Content-Disposition: form-data; name=`"$k`"`r`n`r`n")
                    [void]$sb.Append("$($fields[$k])`r`n")
                }
                [void]$sb.Append("--$boundary--`r`n")
                $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($sb.ToString())
                $null = Invoke-WebRequest -Uri $postUrl -Method Post -Body $bodyBytes -ContentType "multipart/form-data; boundary=$boundary" -WebSession $res.ctx.sess -UseBasicParsing -TimeoutSec 25 -MaximumRedirection 5

                # Verify persisted
                $check = Fetch-EmisBySku $envMap $prod.sku
                $verifiedCost = [double]$check.prod.cost_price
                if ([Math]::Abs($verifiedCost - $targetCost) -gt 0.01) {
                    throw "EMIS verification mismatch: expected Rs $targetStr, found Rs $verifiedCost"
                }
                if ($b.monitor_id) {
                    Invoke-DbWrite {
                        param($wdb)
                        [void][DashSql]::Exec($wdb, "UPDATE buybox_monitors SET last_emis_cost=?, last_emis_checked=? WHERE id=?", @($verifiedCost, (Now-Ist), [int64]$b.monitor_id))
                        [void][DashSql]::Exec($wdb, "INSERT INTO reprice_logs (monitor_id,chat_id,sku,old_cost_price,new_cost_price,verified_cost_price,seller_before,seller_after,dry_run,status,note,created_at) VALUES (?,?,?,?,?,?,'','',0,'UPDATED',?,?)", @([int64]$b.monitor_id, [int64]$b.chat_id, $prod.sku, $liveCost, $targetCost, $verifiedCost, "Dashboard LIVE update verified", (Now-Ist)))
                    } | Out-Null
                }
                Send-Json $resp @{ ok = $true; dry_run = $false; message = "LIVE updated & verified $($prod.sku): Rs $liveCost -> Rs $verifiedCost" }
                continue
            }

            $resp.StatusCode = 404
            Send-Json $resp @{ ok = $false; error = "Not found: $path" } 404
        } catch {
            Send-Json $resp @{ ok = $false; error = $_.Exception.Message } 400
        }
    }
} finally {
    $listener.Stop()
    $listener.Close()
}
