<#
.SYNOPSIS
  Black-box smoke test for the built DiskLens distribution.

.DESCRIPTION
  Runs the frozen executables in dist\DiskLens against an isolated temporary
  fixture and data directory (nothing in the user's real cache or profile is
  touched; DISKLENS_DATA_DIR points into the temp folder).

  Checks: version, bundled Czkawka engine, bundled rules, scan invariants
  (hard link charged once, junction skipped), duplicate detection, plan, apply
  (quarantine), restore, purge, and that the windowed GUI starts offscreen.

  Exits 0 only when every check passes.
#>
[CmdletBinding()]
param(
    [string]$Dist = '',
    [int]$GuiSeconds = 8,
    [switch]$Keep
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Dist) { $Dist = Join-Path $Root 'dist\DiskLens' }
$Cli = Join-Path $Dist 'disklens-cli.exe'
$Gui = Join-Path $Dist 'DiskLens.exe'
if (-not (Test-Path $Cli)) { throw "missing $Cli (run scripts\build.ps1 first)" }
if (-not (Test-Path $Gui)) { throw "missing $Gui (run scripts\build.ps1 first)" }

$script:Failed = 0
$script:Passed = 0
function Check([string]$Name, [bool]$Cond, [string]$Detail = '') {
    if ($Cond) { $script:Passed++; Write-Host ("PASS  {0}  {1}" -f $Name, $Detail) }
    else { $script:Failed++; Write-Host ("FAIL  {0}  {1}" -f $Name, $Detail) }
}
function Invoke-Cli {
    # Native tools may write progress/diagnostics to stderr; never treat that as a PowerShell error.
    $ErrorActionPreference = 'Continue'
    $prev = $PSNativeCommandUseErrorActionPreference
    $PSNativeCommandUseErrorActionPreference = $false
    try {
        $out = & $Cli @args 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        $PSNativeCommandUseErrorActionPreference = $prev
    }
    return @{ Code = $code; Lines = @($out) }
}
function Invoke-Json {
    $r = Invoke-Cli @args
    if ($r.Code -ne 0) { throw ("cli failed rc={0}: {1}" -f $r.Code, ($r.Lines -join ' | ')) }
    $text = ($r.Lines | ForEach-Object { "$_" }) -join "`n"
    return ($text | ConvertFrom-Json)
}

$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("disklens-smoke-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
$Fx = Join-Path $Tmp 'fx'
$Data = Join-Path $Tmp 'data'
$oldData = $env:DISKLENS_DATA_DIR
$oldQt = $env:QT_QPA_PLATFORM
$guiProc = $null
try {
    New-Item -ItemType Directory -Force -Path (Join-Path $Fx 'docs'), (Join-Path $Fx 'docs\nested'), (Join-Path $Fx 'cache'), (Join-Path $Fx 'media'), $Data | Out-Null
    [IO.File]::WriteAllBytes((Join-Path $Fx 'docs\a.txt'), (New-Object byte[] 960))
    [IO.File]::WriteAllBytes((Join-Path $Fx 'docs\b.txt'), (New-Object byte[] 2048))
    [IO.File]::WriteAllBytes((Join-Path $Fx 'docs\nested\d.txt'), (New-Object byte[] 100))
    [IO.File]::WriteAllBytes((Join-Path $Fx 'cache\c.bin'), (New-Object byte[] 4096))
    $rng = [System.Random]::new(42)
    $blob = New-Object byte[] 16384
    $rng.NextBytes($blob)
    [IO.File]::WriteAllBytes((Join-Path $Fx 'media\one.bin'), $blob)
    Start-Sleep -Milliseconds 40
    [IO.File]::WriteAllBytes((Join-Path $Fx 'media\two.bin'), $blob)
    New-Item -ItemType HardLink -Path (Join-Path $Fx 'media\one_hard.bin') -Target (Join-Path $Fx 'media\one.bin') | Out-Null
    New-Item -ItemType Junction -Path (Join-Path $Fx 'media\junction_out') -Target (Join-Path $Fx 'docs') | Out-Null

    $env:DISKLENS_DATA_DIR = $Data
    $env:PYTHONUTF8 = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'

    # --- version -------------------------------------------------------------
    $ver = Invoke-Cli '--version'
    Check 'version' ($ver.Code -eq 0 -and (($ver.Lines -join ' ') -match '^disklens \d+\.\d+\.\d+')) (($ver.Lines -join ' ').Trim())

    # --- bundled engine ------------------------------------------------------
    $eng = Invoke-Json 'engines' '--json'
    Check 'bundled czkawka available' ([bool]$eng.available) ("{0} {1}" -f $eng.version, $eng.path)
    Check 'engine path is inside dist' ((("$($eng.path)").ToLower().StartsWith($Dist.ToLower())))

    # --- bundled rules -------------------------------------------------------
    $rules = @(Invoke-Json 'rules' 'list' '--json')
    Check 'bundled rules loaded' ($rules.Count -ge 20) ("count={0}" -f $rules.Count)
    $oneRule = Join-Path $Dist '_internal\disklens\kb\rules\pip.cache.json'
    $val = Invoke-Cli 'rules' 'validate' $oneRule
    Check 'rules validate bundled file' ($val.Code -eq 0) ("rc={0}" -f $val.Code)
    $pack = Invoke-Json 'rules' 'export'
    Check 'rules export includes builtin pack' (@($pack.rules).Count -ge 20 -and "$($pack.schema)" -like 'disklens.rulepack*') ("schema={0} rules={1}" -f $pack.schema, @($pack.rules).Count)

    # --- scan ----------------------------------------------------------------
    $s = Invoke-Json 'scan' $Fx '--json'
    Check 'scan complete' ($s.status -eq 'complete' -and $s.errors -eq 0) ("snapshot #{0} files={1} dirs={2} dur={3:N3}s" -f $s.snapshot_id, $s.files, $s.dirs, $s.duration_s)
    Check 'scan files=7 (junction not followed)' ($s.files -eq 7) ("files={0}" -f $s.files)
    Check 'logical bytes counts every path' ($s.logical_bytes -eq 56356) ("logical={0}" -f $s.logical_bytes)
    Check 'unique bytes charges hard link once' ($s.unique_bytes -eq 39972) ("unique={0}" -f $s.unique_bytes)

    # --- aggregates ----------------------------------------------------------
    $top = @(Invoke-Json 'top' "$($s.snapshot_id)" '--limit' '3' '--json')
    Check 'top files ordered' ($top.Count -eq 3 -and $top[0].charge_bytes -eq 16384) ("top3={0}" -f (($top | ForEach-Object { $_.rel_path }) -join ', '))
    $tree = Invoke-Json 'tree' "$($s.snapshot_id)" '--depth' '1' '--json'
    Check 'tree root bytes' ([bool]$tree) ("root=" + $tree.name)

    # --- duplicates (real Czkawka) -------------------------------------------
    $du = Invoke-Json 'dupes' (Join-Path $Fx 'media') '--min-size' '1024' '--json'
    Check 'dupes: one group, 16 KiB reclaimable' ($du.groups.Count -eq 1 -and $du.total_reclaimable -eq 16384) ("groups={0} reclaimable={1}" -f @($du.groups).Count, $du.total_reclaimable)

    # --- plan ----------------------------------------------------------------
    $plans = @(Invoke-Json 'plan' "$($s.snapshot_id)" '--target-gb' '0.00001' '--json')
    $bal = $plans | Where-Object { $_.profile -eq 'balanced' } | Select-Object -First 1
    Check 'plan: three profiles' ($plans.Count -eq 3) (($plans | ForEach-Object { $_.profile }) -join ', ')
    Check 'plan: balanced feasible' ([bool]$bal -and $bal.feasible -and $bal.total_bytes -ge $bal.target_bytes) ("total={0} target={1}" -f $bal.total_bytes, $bal.target_bytes)
    $cid = $null
    if ($bal -and @($bal.items).Count -gt 0) { $cid = $bal.items[0].id }

    # --- apply (quarantine) -> restore ---------------------------------------
    if ($cid) {
        $ap = Invoke-Json 'apply' "$($s.snapshot_id)" '--candidate' $cid '--yes' '--json'
        $op1 = $ap.op_id
        Check 'apply done' ($ap.operation.status -eq 'done' -and $ap.operation.executed_bytes -eq 16384) ("op #{0} mode={1} executed={2} freed_measured={3}" -f $op1, $ap.operation.mode, $ap.operation.executed_bytes, $ap.operation.freed_measured)
        Check 'quarantine removed only the duplicate copy' ((-not (Test-Path (Join-Path $Fx 'media\two.bin'))) -and (Test-Path (Join-Path $Fx 'media\one.bin')) -and (Test-Path (Join-Path $Fx 'media\one_hard.bin')))
        $mp = Join-Path $Data ("quarantine\op-{0}\manifest.json" -f $op1)
        Check 'quarantine manifest written' (Test-Path $mp) $mp

        $rs = Invoke-Cli 'ops' 'restore' "$op1"
        $restored = Test-Path (Join-Path $Fx 'media\two.bin')
        Check 'restore brings the file back' ($rs.Code -eq 0 -and $restored) ("rc={0} restored={1}" -f $rs.Code, $restored)

        $ap2 = Invoke-Json 'apply' "$($s.snapshot_id)" '--candidate' $cid '--yes' '--json'
        $op2 = $ap2.op_id
        $pg = Invoke-Json 'ops' 'purge' "$op2" '--json'
        $gone = -not (Test-Path (Join-Path $Fx 'media\two.bin'))
        Check 'apply again + purge' ($pg.error -eq $null -and $pg.freed_bytes -eq 16384 -and $gone) ("op #{0} purged freed={1} files={2}" -f $op2, $pg.freed_bytes, $pg.files)

        $opList = @(Invoke-Json 'ops' 'list' '--json')
        Check 'operation ledger kept' ($opList.Count -ge 2) ("operations={0}" -f $opList.Count)
    }
    else {
        Check 'plan produced a candidate id' $false 'no balanced item'
    }

    # --- diff ----------------------------------------------------------------
    $env:DISKLENS_DATA_DIR = (Join-Path $Tmp 'data-diff')
    $s1 = Invoke-Json 'scan' $Fx '--json'
    [IO.File]::WriteAllBytes((Join-Path $Fx 'cache\new.bin'), (New-Object byte[] 5000))
    [IO.File]::WriteAllBytes((Join-Path $Fx 'docs\b.txt'), (New-Object byte[] 3000))
    $s2 = Invoke-Json 'scan' $Fx '--json'
    $df = Invoke-Json 'diff' "$($s1.snapshot_id)" "$($s2.snapshot_id)" '--json'
    Check 'diff: added + grew' ($df.added_files.Count -eq 1 -and $df.grew_files.Count -eq 1 -and $df.added_bytes -eq 5000 -and $df.grew_bytes -eq 952 -and $df.delta_bytes -eq 5952) ("added={0} grew={1} delta={2}" -f $df.added_bytes, $df.grew_bytes, $df.delta_bytes)
    $env:DISKLENS_DATA_DIR = $Data

    # --- GUI (offscreen; never steals focus) --------------------------------
    if ($oldQt) { $env:QT_QPA_PLATFORM = 'offscreen' } else { $env:QT_QPA_PLATFORM = 'offscreen' }
    $guiDb = Join-Path $Tmp 'gui.db'
    $guiProc = Start-Process -FilePath $Gui -ArgumentList @('--db', $guiDb) -PassThru
    Start-Sleep -Seconds $GuiSeconds
    $guiProc.Refresh()
    $alive = -not $guiProc.HasExited
    $ws = 0
    if ($alive) { $ws = [math]::Round($guiProc.WorkingSet64 / 1MB, 1); Stop-Process -Id $guiProc.Id -Force -ErrorAction SilentlyContinue; $guiProc = $null }
    Check 'GUI stays alive offscreen' ($alive -and (Test-Path $guiDb)) ("ws={0} MB db={1}" -f $ws, (Test-Path $guiDb))
}
catch {
    $script:Failed++
    Write-Host ("FAIL  exception: {0}" -f $_.Exception.Message)
}
finally {
    if ($guiProc -and -not $guiProc.HasExited) { Stop-Process -Id $guiProc.Id -Force -ErrorAction SilentlyContinue }
    $env:DISKLENS_DATA_DIR = $oldData
    $env:QT_QPA_PLATFORM = $oldQt
    $junc = Join-Path $Fx 'media\junction_out'
    if (Test-Path $junc) { cmd /c rmdir "$junc" | Out-Null }
    if (-not $Keep -and (Test-Path $Tmp)) { Remove-Item -LiteralPath $Tmp -Recurse -Force -ErrorAction SilentlyContinue }
    elseif ($Keep) { Write-Host "kept: $Tmp" }
}
Write-Host ("== built smoke: {0} passed, {1} failed" -f $script:Passed, $script:Failed)
if ($script:Failed -gt 0) { exit 1 }
exit 0
