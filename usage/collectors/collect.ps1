# collect.ps1 - scan qoder CLI transcripts and emit JSON usage stats (incremental)
# Newer Qoder transcripts carry real usage; older ones write all-zero usage, so those messages
# are ESTIMATED from the transcript text with a model fitted on the real ones (see below).
#
# Incremental: per-file stats are cached in files-state.json keyed by path+mtime+size,
# so a rescan only re-parses new/changed transcripts (usually a few seconds).
param([switch]$Full, [string]$StatePath = '')
$ErrorActionPreference = 'SilentlyContinue'
# ensure UTF-8 output when piped/captured (PS 5.1 defaults to OEM codepage)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false

$conv = 0.32      # chars -> tokens; no longer used by Qoder, only echoed for collect-kiro's footnote
# Qoder estimate for transcripts whose usage is all zero (2026-12-08 fit on 44,247 messages that
# DO carry real usage, ~6.48B input tokens; file-holdout total error 0.1%, time-split +6%):
#   input  tokens = $EstB + $EstA * min(chars of all >=30-char lines before the message, $EstC)
#   output tokens = $OutText*text chars + $OutThink*thinking chars + $OutTool*tool_use input chars
# One estimate per message.id (a response is split into ~2.2-2.6 lines sharing it). The old
# per-line, 0.32 token/char, hard-capped version overshot real input by 2.73x on the same data.
$EstA = 0.1194; $EstB = 27976; $EstC = 1150000
$OutText = 0.489; $OutThink = 0.245; $OutTool = 0.447
$StateVersion = 11  # bump when estimation logic changes (invalidates old cache)
if (-not $StatePath) { $StatePath = Join-Path $PSScriptRoot 'files-state.json' }

# Canonical rule lives in usage/core.py norm_model (parity enforced by tests/test_core.py).
# Changing behaviour here also means bumping $StateVersion (full rescan).
function NormModel([string]$s) {
  $t = "$s".Trim().ToLower()                          # "$s" turns $null into ''
  if ($t -eq '' -or $t -eq '<synthetic>') { return 'unknown' }
  $i = $t.LastIndexOf('/')
  if ($i -ge 0) { $t = $t.Substring($i + 1) }
  $t = $t -replace '(-[a-z]{1,4})?-[0-9]{4,8}$', ''   # single-quoted: $ must not interpolate
  $t = $t -replace '[-_.]+$', ''
  if ($t -eq '' -or $t -eq '<synthetic>') { return 'unknown' }
  return $t
}

# Accumulate into a per-model bucket. Never assign a cached hashtable by reference here:
# $acc[$k] = $cached[$k] aliases it, and aggregation runs before the state file is saved,
# so the all-files sum would be written back into per-file state and inflate every later run.
# inT/outT are REAL tokens (new Qoder transcripts carry usage); inC/outC are estimated chars.
# Both can coexist in one model bucket: older calls fall back to the character estimate.
function Add-Model([hashtable]$m, [string]$model, [int]$req, [long]$inC, [long]$outC, [long]$inT = 0, [long]$outT = 0) {
  if ($null -eq $m[$model]) { $m[$model] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0 } }
  $m[$model].req  += $req
  $m[$model].inC  += $inC
  $m[$model].outC += $outC
  $m[$model].inT  += $inT
  $m[$model].outT += $outT
}

$roots = @(
  @{ key = 'intl'; label = 'Qoder CLI 国际版 (.qoder)';   path = "$env:USERPROFILE\.qoder\projects";   real = $false },
  @{ key = 'cn';   label = 'Qoder CLI 国内版 (.qoder-cn)'; path = "$env:USERPROFILE\.qoder-cn\projects"; real = $false },
  # Claude Code transcripts record REAL usage tokens -> direct sum, no estimation/cap
  @{ key = 'cc';   label = 'Claude Code (.claude)';        path = "$env:USERPROFILE\.claude\projects"; real = $true },
  # CodeBuddy: real usage (providerData.usage camel keys), epoch-ms timestamps
  @{ key = 'codebuddy'; label = 'CodeBuddy (.codebuddy)';  path = "$env:USERPROFILE\.codebuddy\projects"; real = $true },
  # WorkBuddy writes the same record schema as CodeBuddy, so it shares the branch below
  @{ key = 'workbuddy'; label = 'WorkBuddy (.workbuddy)';  path = "$env:USERPROFILE\.workbuddy\projects"; real = $true },
  # Cline CLI: per-session *.messages.json with metrics.inputTokens/outputTokens + epoch-ms ts
  @{ key = 'cline'; label = 'Cline CLI (.cline)'; path = "$env:USERPROFILE\.cline\data\sessions"; real = $true; filter = '*.messages.json' },
  # Cline VSCode extension (older): per-task api_conversation_history.json with metrics.tokens
  @{ key = 'cline-vsc'; label = 'Cline (VSCode 插件)'; path = "$env:APPDATA\Code\User\globalStorage\saoudrizwan.claude-dev\tasks"; real = $true; filter = 'api_conversation_history.json' },
  # Reasonix: per-request stats jsonl (prompt/completion/cache, ISO+tz timestamps)
  @{ key = 'reasonix'; label = 'Reasonix'; path = "$env:APPDATA\reasonix\stats"; real = $true }
)

# ---- load state: path -> @{ mtime; size; days = { day -> @{req;inC;outC;m{model}} } } ----
$state = @{}
if (-not $Full -and (Test-Path $StatePath)) {
  try {
    $raw = Get-Content $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($raw.version -eq $StateVersion) {
      foreach ($p in $raw.files.PSObject.Properties) {
        $e = $p.Value
        $days = @{}
        foreach ($d in $e.days.PSObject.Properties) {
          # $null test is mandatory: SilentlyContinue swallows the error from indexing $null,
          # which would drop model data silently while every source total still looked right.
          $mm = @{}
          if ($null -ne $d.Value.m) {
            foreach ($mp in $d.Value.m.PSObject.Properties) {
              $mm[$mp.Name] = @{ req = [int]$mp.Value.req; inC = [long]$mp.Value.inC; outC = [long]$mp.Value.outC; inT = [long]$mp.Value.inT; outT = [long]$mp.Value.outT }
            }
          }
          $days[$d.Name] = @{ req = [int]$d.Value.requests; inC = [long]$d.Value.inC; outC = [long]$d.Value.outC; inT = [long]$d.Value.inT; outT = [long]$d.Value.outT; m = $mm }
        }
        $state[$p.Name] = @{ mtime = $e.mtime; size = [long]$e.size; root = $e.root; days = $days }
      }
    }
  } catch { $state = @{} }
}

$seen = @{}
$reused = 0; $reparsed = 0
foreach ($r in $roots) {
  $flt = '*.jsonl'
  if ($r.filter) { $flt = $r.filter }
  $files = Get-ChildItem $r.path -Recurse -File -Filter $flt -ErrorAction SilentlyContinue
  foreach ($f in $files) {
    $seen[$f.FullName] = $true
    $mtime = $f.LastWriteTimeUtc.ToString('o')
    $old = $state[$f.FullName]
    if ($old -and $old.mtime -eq $mtime -and $old.size -eq $f.Length) {
      $reused++
      continue  # unchanged, keep cached per-file stats
    }
    # ---- parse one transcript ----
    $ctx = [long]0
    $days = @{}
    $qagg = @{}
    $curModel = ''
    $ln = 0
    # Cline (CLI + VSCode): whole-file JSON array; CLI uses metrics.{inputTokens,outputTokens},
    # VSCode extension uses metrics.tokens.{prompt,completion}; both carry epoch-ms ts
    if ($r.key -eq 'cline' -or $r.key -eq 'cline-vsc') {
      try {
        $obj = Get-Content $f.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
        # CLI: {version, messages:[...]};  VSCode extension: top-level array
        $arr = $obj
        if ($obj -is [array]) { $arr = $obj } elseif ($obj.messages) { $arr = $obj.messages }
        foreach ($e in $arr) {
          if ($e.role -ne 'assistant') { continue }
          if (-not $e.metrics) { continue }
          $inT = $null; $outT = $null
          if ($e.metrics.inputTokens -ne $null) {
            $inT = [long]$e.metrics.inputTokens
            $outT = [long]$e.metrics.outputTokens
          } elseif ($e.metrics.tokens) {
            $inT = [long]$e.metrics.tokens.prompt
            $outT = [long]$e.metrics.tokens.completion
          }
          if ($null -eq $inT) { continue }
          $d = 'unknown'
          if ($e.ts) {
            try { $d = [DateTimeOffset]::FromUnixTimeMilliseconds([long]$e.ts).UtcDateTime.ToString('yyyy-MM-dd') } catch {}
          }
          if (-not $days[$d]) { $days[$d] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
          $days[$d].req++
          $days[$d].inC += $inT
          $days[$d].outC += $outT
          Add-Model $days[$d].m (NormModel $e.modelInfo.id) 1 $inT $outT
        }
      } catch {}
      $state[$f.FullName] = @{ mtime = $mtime; size = $f.Length; root = $r.key; days = $days }
      $reparsed++
      continue
    }
    foreach ($line in [System.IO.File]::ReadLines($f.FullName)) {
      $ln++
      if ($line.Length -lt 30) { continue }
      # Qoder CLI 1.1.84: an auto-routed turn still writes "model":"auto" on every
      # assistant line, but the human prompt records the model auto picked in its
      # businessModelKey. Track it so those tokens land on qfmodel/dfmodel, not Auto.
      if ($r.key -eq 'intl' -or $r.key -eq 'cn') {
        if ($line -like '*"businessModelKey":"*') {
          $bm = [regex]::Match($line, '"businessModelKey":"([^"]+)"')
          if ($bm.Success) { $curModel = $bm.Groups[1].Value }
        }
      }
      # Reasonix: per-request JSON lines, prompt/completion, ISO timestamp with tz
      if ($r.key -eq 'reasonix') {
        try { $o = $line | ConvertFrom-Json } catch { continue }
        if ($null -eq $o -or $null -eq $o.prompt) { continue }
        $d = 'unknown'
        if ($o.ts) {
          try { $d = ([DateTimeOffset]::Parse([string]$o.ts, [Globalization.CultureInfo]::InvariantCulture)).UtcDateTime.ToString('yyyy-MM-dd') } catch {}
        }
        if (-not $days[$d]) { $days[$d] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
        $rq = 1
        if ($o.requests) { $rq = [int]$o.requests }
        $rp = [long]$o.prompt
        $rc = [long]$o.completion
        $days[$d].req += $rq
        $days[$d].inC += $rp
        $days[$d].outC += $rc
        Add-Model $days[$d].m (NormModel $o.model) $rq $rp $rc
        continue
      }
      # CodeBuddy / WorkBuddy: gate on the usage keys, never on role -- tool-call turns are written as
      # type:"function_call" with no role field and carry most of the usage. inputTokens already
      # includes cache hits (cached_tokens is a subset), so don't add cache fields like the Claude
      # branch. camel / message.usage snake / rawUsage hold the same numbers; take exactly one.
      if ($r.key -eq 'codebuddy' -or $r.key -eq 'workbuddy') {
        # [regex]::Match, not two chained -match: the second -match overwrites $matches, which
        # would feed outputTokens into $inT and leave $matches[2] ($outT) null.
        $cbIn = [regex]::Match($line, '"inputTokens":(\d+)')
        $cbOut = [regex]::Match($line, '"outputTokens":(\d+)')
        if ($cbIn.Success -and $cbOut.Success) {
          $inT = [long]$cbIn.Groups[1].Value; $outT = [long]$cbOut.Groups[1].Value
          $d = 'unknown'
          if ($line -match '"timestamp":(\d{13})') {
            $d = [DateTimeOffset]::FromUnixTimeMilliseconds([long]$matches[1]).UtcDateTime.ToString('yyyy-MM-dd')
          }
          # [^}]* can't cross the '}' embedded in providerData.reasoning; anchor on the next key
          $rawM = ''
          if ($line -match '"model":"([^"]+)","requestModelId"') { $rawM = $matches[1] }
          if (-not $days[$d]) { $days[$d] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
          $days[$d].req++
          $days[$d].inC += $inT
          $days[$d].outC += $outT
          Add-Model $days[$d].m (NormModel $rawM) 1 $inT $outT
        }
        continue
      }
      if ($line -like '*"type":"assistant"*') {
        $d = 'unknown'
        if ($line -match '"timestamp":"(\d{4}-\d{2}-\d{2})') { $d = $matches[1] }
        # "model":" occurs exactly once per assistant line in qoder + claude transcripts
        $rawM = ''
        if ($line -match '"model":"([^"]+)"') { $rawM = $matches[1] }
        if ($rawM -eq 'auto' -and $curModel) { $rawM = $curModel }
        $model = NormModel $rawM
        if (-not $days[$d]) { $days[$d] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
        if ($r.real) {
          # Claude Code: sum REAL usage tokens (input + cache read/creation as input side)
          if ($line -match '"usage":\{[^}]*"input_tokens":(\d+)[^}]*"cache_creation_input_tokens":(\d+)[^}]*"cache_read_input_tokens":(\d+)[^}]*"output_tokens":(\d+)') {
            $ui = [long]$matches[1] + [long]$matches[2] + [long]$matches[3]
            $uo = [long]$matches[4]
            $days[$d].req++
            $days[$d].inC += $ui
            $days[$d].outC += $uo
            Add-Model $days[$d].m $model 1 $ui $uo
          }
          continue
        }
        # Qoder: newer transcripts carry REAL usage on the line that ends the message (thinking /
        # text / tool_use are split into several lines sharing message.id, so fold by id first --
        # otherwise the request count inflates ~2.5x). input_tokens already includes cache_read
        # (verified against the CPA panel 2026-11-02), so do NOT add cache on top.
        # Older transcripts write all-zero usage -> estimate once per message (see $EstA above):
        # ctx0 is the context size when the message's FIRST line arrives; text / thinking /
        # tool_use input chars are summed over all of its lines.
        $midM = [regex]::Match($line, '"message":\{"id":"([^"]+)"')
        $lineKey = if ($midM.Success) { $midM.Groups[1].Value } else { "line:$ln" }
        if (-not $qagg.ContainsKey($lineKey)) {
          $qagg[$lineKey] = @{ day = $d; model = $model; lines = 0; ctx0 = $ctx; txt = [long]0; thk = [long]0; tu = [long]0; inT = [long]0; outT = [long]0 }
        }
        $qa = $qagg[$lineKey]
        $qa.lines++
        foreach ($tx in [regex]::Matches($line, '"text":"((?:[^"\\]|\\.)*)"')) { $qa.txt += $tx.Groups[1].Value.Length }
        foreach ($tx in [regex]::Matches($line, '"thinking":"((?:[^"\\]|\\.)*)"')) { $qa.thk += $tx.Groups[1].Value.Length }
        foreach ($tx in [regex]::Matches($line, '"input":(\{.*?\}),"')) { $qa.tu += $tx.Groups[1].Value.Length }
        # Last top-level usage object wins: content precedes usage, and quotes inside tool strings
        # are backslash-escaped so they cannot match these key patterns.
        $us = $line.LastIndexOf('"usage":{')
        if ($us -ge 0) {
          $ue = $line.IndexOf('"server_tool_use"', $us)
          if ($ue -lt 0) { $ue = [Math]::Min($line.Length, $us + 600) }
          $u = $line.Substring($us, $ue - $us)
          $mi = [regex]::Match($u, '"input_tokens":(\d+)')
          $mo = [regex]::Match($u, '"output_tokens":(\d+)')
          $ri = if ($mi.Success) { [long]$mi.Groups[1].Value } else { [long]0 }
          $ro = if ($mo.Success) { [long]$mo.Groups[1].Value } else { [long]0 }
          if ($ri + $ro -gt 0) {   # all-zero usage = old transcript, stay on the estimate
            if ($ri -gt $qa.inT) { $qa.inT = $ri }
            if ($ro -gt $qa.outT) { $qa.outT = $ro }
          }
        }
      }
      if (-not $r.real) { $ctx += $line.Length }   # uncapped: the estimator saturates at $EstC itself
    }
    # fold per-message Qoder aggregates: real usage wins, otherwise the per-message estimate
    foreach ($qa in $qagg.Values) {
      if (-not $days[$qa.day]) { $days[$qa.day] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
      if ($qa.inT + $qa.outT -gt 0) {
        $days[$qa.day].req++
        $days[$qa.day].inT += $qa.inT
        $days[$qa.day].outT += $qa.outT
        Add-Model $days[$qa.day].m $qa.model 1 0 0 $qa.inT $qa.outT
      } else {
        # inC/outC hold ESTIMATED TOKENS here (not chars), so the aggregate multiplier is 1
        $estIn  = [long][Math]::Round($EstB + $EstA * [Math]::Min($qa.ctx0, $EstC))
        $estOut = [long][Math]::Round($OutText * $qa.txt + $OutThink * $qa.thk + $OutTool * $qa.tu)
        $days[$qa.day].req++
        $days[$qa.day].inC += $estIn
        $days[$qa.day].outC += $estOut
        Add-Model $days[$qa.day].m $qa.model 1 $estIn $estOut
      }
    }
    $state[$f.FullName] = @{ mtime = $mtime; size = $f.Length; root = $r.key; days = $days }
    $reparsed++
  }
}
# drop entries for deleted files
foreach ($k in @($state.Keys)) { if (-not $seen.ContainsKey($k)) { $state.Remove($k) } }

# ---- aggregate ----
$outRoots = @()
foreach ($r in $roots) {
  $day = @{}
  $sess = 0
  foreach ($e in $state.Values) {
    if ($e.root -ne $r.key) { continue }
    $sess++
    foreach ($k in $e.days.Keys) {
      $v = $e.days[$k]
      if (-not $day[$k]) { $day[$k] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0; m = @{} } }
      $day[$k].req += $v.req; $day[$k].inC += $v.inC; $day[$k].outC += $v.outC; $day[$k].inT += $v.inT; $day[$k].outT += $v.outT
      if ($null -ne $v.m) {
        foreach ($mk in $v.m.Keys) {
          $mv = $v.m[$mk]
          # copy-in, never `$day[$k].m[$mk] = $mv` -- that aliases per-file state and the
          # sum would then be persisted back, permanently inflating later incremental runs
          if ($null -eq $day[$k].m[$mk]) { $day[$k].m[$mk] = @{ req = 0; inC = [long]0; outC = [long]0; inT = [long]0; outT = [long]0 } }
          $day[$k].m[$mk].req  += $mv.req
          $day[$k].m[$mk].inC  += $mv.inC
          $day[$k].m[$mk].outC += $mv.outC
          $day[$k].m[$mk].inT  += $mv.inT
          $day[$k].m[$mk].outT += $mv.outT
        }
      }
    }
  }
  $days = @()
  $mult = 1   # inC/outC are tokens for every root (Qoder estimates are tokens since state v11)
  foreach ($k in ($day.Keys | Sort-Object)) {
    $v = $day[$k]
    $bm = [ordered]@{}
    foreach ($mk in ($v.m.Keys | Sort-Object)) {
      $mv = $v.m[$mk]
      $bm[$mk] = [pscustomobject]@{
        requests = $mv.req
        inTokens  = [long][Math]::Round($mv.inC * $mult + $mv.inT)
        outTokens = [long][Math]::Round($mv.outC * $mult + $mv.outT)
      }
    }
    $dayIn  = [long][Math]::Round($v.inC * $mult + $v.inT)
    $dayOut = [long][Math]::Round($v.outC * $mult + $v.outT)
    # page labels: real vs estimated share of this day (Qoder can mix both)
    [long]$dayReal = if ($r.real) { $dayIn + $dayOut } else { $v.inT + $v.outT }
    [long]$dayEst  = if ($r.real) { 0 } else { $v.inC + $v.outC }
    $days += [pscustomobject]@{
      day = $k; requests = $v.req
      inTokens  = $dayIn
      outTokens = $dayOut
      realTokens = $dayReal; estTokens = $dayEst
      byModel = $bm
    }
  }
  [long]$inSum  = ($days | Measure-Object -Property inTokens -Sum).Sum
  [long]$outSum = ($days | Measure-Object -Property outTokens -Sum).Sum
  [long]$realSum = ($days | Measure-Object -Property realTokens -Sum).Sum
  [long]$estSum  = ($days | Measure-Object -Property estTokens -Sum).Sum
  $reqSum = ($days | Measure-Object -Property requests -Sum).Sum
  $outRoots += [pscustomobject]@{
    key = $r.key; label = $r.label; sessions = $sess; real = [bool]$r.real
    requests = [int]$reqSum; inTokens = $inSum; outTokens = $outSum
    realTokens = $realSum; estTokens = $estSum; days = $days
  }
}

# ---- save state ----
$save = [ordered]@{}
foreach ($k in ($state.Keys | Sort-Object)) {
  $e = $state[$k]
  $dobj = [ordered]@{}
  foreach ($dk in ($e.days.Keys | Sort-Object)) {
    $dv = $e.days[$dk]
    $mm = [ordered]@{}
    if ($null -ne $dv.m) {
      foreach ($mk in ($dv.m.Keys | Sort-Object)) {
        $mv = $dv.m[$mk]
        $mm[$mk] = [ordered]@{ req = $mv.req; inC = $mv.inC; outC = $mv.outC; inT = $mv.inT; outT = $mv.outT }
      }
    }
    $dobj[$dk] = [ordered]@{ requests = $dv.req; inC = $dv.inC; outC = $dv.outC; inT = $dv.inT; outT = $dv.outT; m = $mm }
  }
  $save[$k] = [ordered]@{ mtime = $e.mtime; size = $e.size; root = $e.root; days = $dobj }
}
$saveObj = [ordered]@{ version = $StateVersion; files = [pscustomobject]$save }
# Depth must stay well above the nesting: roots -> days -> day -> byModel -> model -> fields
# needs 6 exactly, so the old -Depth 6 had zero headroom and would have emitted the string
# "System.Collections.Hashtable", which the front end iterates as 28 bogus character models.
$stateDir = Split-Path $StatePath -Parent
if ($stateDir -and -not (Test-Path $stateDir)) { New-Item -ItemType Directory -Path $stateDir -Force | Out-Null }
$tmpState = "$StatePath.tmp"
$jsonText = $saveObj | ConvertTo-Json -Depth 10 -Compress
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($tmpState, $jsonText, $utf8NoBom)
try {
  if (Test-Path $StatePath) { [System.IO.File]::Replace($tmpState, $StatePath, $null) }
  else { [System.IO.File]::Move($tmpState, $StatePath) }
} catch {
  [System.IO.File]::WriteAllText($StatePath, $jsonText, $utf8NoBom)
}

[pscustomobject]@{
  generatedAt = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
  conv        = $conv
  stateVersion = $StateVersion
  incremental = -not $Full
  reusedFiles = $reused
  reparsedFiles = $reparsed
  note        = 'qoder uses real per-call usage when transcripts carry it (input_tokens already includes cache), otherwise character-based estimates; claude code values are REAL usage tokens from transcripts; byModel keys are normalized (provider prefix and date suffix stripped), cost only comes from cc-switch'
  roots       = $outRoots
} | ConvertTo-Json -Depth 10 -Compress
