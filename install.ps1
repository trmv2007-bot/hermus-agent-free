# ROVER — one-shot repository installer for Windows PowerShell.
# Downloads the repository when needed, then delegates the full environment
# setup to the canonical setup.ps1.
[CmdletBinding()]
param(
  [string]$InstallDir = (Join-Path $env:USERPROFILE "rover-agent-free"),
  [string]$Ref = "main",
  [switch]$Repair,
  [switch]$VerifyOnly,
  [switch]$SkipSystem,
  [switch]$SkipOptional
)

$ErrorActionPreference = "Stop"
$repo = "https://github.com/trmv2007-bot/rover-agent-free"
$zipUrl = "$repo/archive/refs/heads/$Ref.zip"
$temp = Join-Path $env:TEMP ("rover-" + [guid]::NewGuid().ToString("N"))
$zip = Join-Path $temp "rover.zip"

function Info($m) { Write-Host "[ROVER] $m" -ForegroundColor Cyan }
function Fail($m) { Write-Host "[ROVER][FAIL] $m" -ForegroundColor Red; exit 1 }

function Invoke-Git([string]$Dir, [string[]]$GitArgs) {
  $ErrorActionPreference = "Continue"
  $lines = @(& git -C $Dir @GitArgs 2>&1)
  [pscustomobject]@{ Code = $LASTEXITCODE; Lines = $lines }
}

function Show-GitLines($Result) {
  foreach ($line in $Result.Lines) { if (("$line").Trim()) { Write-Host "  $line" -ForegroundColor DarkGray } }
}

function Test-ShallowCheckout([string]$Dir) {
  $probe = Invoke-Git $Dir @("rev-parse", "--is-shallow-repository")
  if ($probe.Code -ne 0) { return $false }
  return ((@($probe.Lines) -join "").Trim() -eq "true")
}

function Get-ChangedPaths([string]$Dir) {
  $status = Invoke-Git $Dir @("status", "--porcelain", "--untracked-files=no")
  if ($status.Code -ne 0) { return @() }
  return @($status.Lines | ForEach-Object { "$_" } | Where-Object { $_.Length -gt 3 } | ForEach-Object { $_.Substring(3).Trim() })
}

function Get-LocalCommits([string]$Dir) {
  $log = Invoke-Git $Dir @("log", "--oneline", "--no-decorate", "-n", "5", "HEAD", "--not", "FETCH_HEAD")
  if ($log.Code -ne 0) { return @() }
  return @($log.Lines | ForEach-Object { "$_".Trim() } | Where-Object { $_ })
}

function Format-PathList([string[]]$Paths) {
  $shown = @($Paths | Select-Object -First 8)
  $text = $shown -join ", "
  if ($Paths.Count -gt $shown.Count) { $text = $text + " (+$($Paths.Count - $shown.Count) more)" }
  return $text
}

function Update-ExistingCheckout([string]$Dir, [string]$Ref) {
  Info "Updating existing checkout: $Dir"

  $isShallow = Test-ShallowCheckout $Dir
  if ($isShallow) {
    $fetch = Invoke-Git $Dir @("fetch", "--depth", "1", "origin", $Ref)
  } else {
    $fetch = Invoke-Git $Dir @("fetch", "origin", $Ref)
  }
  if ($fetch.Code -ne 0) { Show-GitLines $fetch; Fail "Git fetch failed." }

  $head = (((Invoke-Git $Dir @("rev-parse", "HEAD")).Lines) -join "").Trim()
  $target = (((Invoke-Git $Dir @("rev-parse", "FETCH_HEAD")).Lines) -join "").Trim()
  if (-not $head -or -not $target) { Fail "Could not read the checkout's commit ids." }
  $shortHead = $head.Substring(0, [Math]::Min(7, $head.Length))
  if ($head -eq $target) {
    Info "Already up to date at $shortHead."
    return
  }

  $changed = @(Get-ChangedPaths $Dir)
  if ($changed.Count -gt 0) {
    Fail ("Existing checkout has local changes to: " + (Format-PathList $changed) + ". Commit, stash, or revert them, then re-run.")
  }

  $branch = Invoke-Git $Dir @("rev-parse", "--verify", "--quiet", "refs/heads/$Ref")
  if ($branch.Code -eq 0) {
    $pick = Invoke-Git $Dir @("checkout", "-q", $Ref)
  } else {
    $pick = Invoke-Git $Dir @("checkout", "-q", "-B", $Ref, "HEAD")
  }
  if ($pick.Code -ne 0) { Show-GitLines $pick; Fail "Could not select ref $Ref." }

  $isAncestor = (Invoke-Git $Dir @("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")).Code -eq 0
  if (-not $isAncestor -and $isShallow) {
    foreach ($depth in @(64, 256, 1024, 4096)) {
      Info "Shallow checkout: extending history by $depth commits to find the common ancestor"
      $deepen = Invoke-Git $Dir @("fetch", "--deepen=$depth", "origin", $Ref)
      if ($deepen.Code -ne 0) { break }
      $isAncestor = (Invoke-Git $Dir @("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")).Code -eq 0
      if ($isAncestor) { break }
      if (-not (Test-ShallowCheckout $Dir)) { break }
    }
    if (-not $isAncestor -and (Test-ShallowCheckout $Dir)) {
      $unshallow = Invoke-Git $Dir @("fetch", "--unshallow", "origin", $Ref)
      if ($unshallow.Code -ne 0) { Show-GitLines $unshallow; Fail "Git fetch failed." }
      $isAncestor = (Invoke-Git $Dir @("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")).Code -eq 0
    }
  }

  if ($isAncestor) {
    $merge = Invoke-Git $Dir @("merge", "--ff-only", "FETCH_HEAD")
    if ($merge.Code -ne 0) { Show-GitLines $merge; Fail "Could not fast-forward the checkout to origin/$Ref." }
    $newHead = (((Invoke-Git $Dir @("rev-parse", "HEAD")).Lines) -join "").Trim()
    $newHead = $newHead.Substring(0, [Math]::Min(7, $newHead.Length))
    Info "Updated to $newHead."
    return
  }

  $commits = @(Get-LocalCommits $Dir)
  if ($commits.Count -gt 0) {
    Fail ("Existing checkout has local commits not in origin/$Ref (" + ($commits -join "; ") + "). Rebase them onto origin/$Ref, or move them aside, then re-run.")
  }
  Fail "Existing checkout does not share history with origin/$Ref. Move it aside and clone again, then re-run."
}

New-Item -ItemType Directory -Force -Path $temp | Out-Null
try {
  $git = Get-Command git -ErrorAction SilentlyContinue
  $gitCheckout = Test-Path (Join-Path $InstallDir ".git")

  if ($gitCheckout -and $git) {
    Update-ExistingCheckout -Dir $InstallDir -Ref $Ref
  } elseif (Test-Path $InstallDir) {
    Fail "Install directory already exists but is not a Git checkout: $InstallDir. Use setup.ps1 there, or choose another InstallDir."
  } else {
    Info "Downloading ROVER $Ref"
    Invoke-WebRequest -UseBasicParsing -Uri $zipUrl -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $temp -Force
    $extracted = Get-ChildItem -Path $temp -Directory | Where-Object { $_.Name -like "rover-agent-free-*" } | Select-Object -First 1
    if (-not $extracted) { Fail "Could not locate the extracted ROVER repository." }
    Move-Item -Path $extracted.FullName -Destination $InstallDir
  }

  $setup = Join-Path $InstallDir "setup.ps1"
  if (-not (Test-Path $setup)) { Fail "setup.ps1 is missing from the repository." }

  $args = @()
  if ($Repair) { $args += "-Repair" }
  if ($VerifyOnly) { $args += "-VerifyOnly" }
  if ($SkipSystem) { $args += "-SkipSystem" }
  if ($SkipOptional) { $args += "-SkipOptional" }

  Info "Starting canonical full installation"
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $setup @args
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
  Remove-Item -Recurse -Force $temp -ErrorAction SilentlyContinue
}
