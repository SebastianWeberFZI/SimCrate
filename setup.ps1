# SimCrate: build the images locally, start the services, check them and run the example client.
#
#   .\setup.ps1                  hub + coarse, detailed, renode, dramsys, renode_dramsys (30-60 min first time)
#   .\setup.ps1 -Quick           hub + coarse only (a few minutes)
#   .\setup.ps1 -WithGem5        also gem5 (its base image builds from source in 2-4 h)
#   .\setup.ps1 example [LEVEL] [client options]   example client against one service (default coarse)
#   .\setup.ps1 bench [--quick] [LEVEL ...]        benchmark client, results in results\bench-<time>\
#   .\setup.ps1 fingerprints                       example client (seed 1, 300 jobs) against every service;
#                                                  compare results\fingerprints.txt with the README
#   .\setup.ps1 status | logs [SERVICE] | down
#
# If scripts are blocked: powershell -ExecutionPolicy Bypass -File .\setup.ps1
# Needs Docker Desktop (or Docker Engine) with Compose v2, or Podman with "podman compose", network
# access for the base images and simulator sources, and about 15 GB of disk (40 GB with gem5).
# Nothing else on the host: the clients run in a container. Works with Windows PowerShell 5.1
# and PowerShell 7. Report: setup-report.txt, full log: setup.log. SIMCRATE_ENGINE=docker|podman.
param(
    [Parameter(Position = 0)] [string] $Command = "setup",
    [switch] $Quick,
    [switch] $WithGem5,
    [switch] $NoCache,
    [Parameter(ValueFromRemainingArguments = $true)] [string[]] $Rest = @()
)
$ErrorActionPreference = "Continue"
Set-Location -LiteralPath $PSScriptRoot
$env:PODMAN_COMPOSE_WARNING_LOGS = "false"
$Log = Join-Path $PSScriptRoot "setup.log"
$Report = Join-Path $PSScriptRoot "setup-report.txt"
$Hub = "http://127.0.0.1:8090"
$script:Results = New-Object System.Collections.Generic.List[string]
$script:Failed = 0

function Fail([string] $msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 2 }

function Test-Cmd([string] $exe, [string[]] $cmdArgs) {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $false }
    & $exe @cmdArgs *> $null
    return ($LASTEXITCODE -eq 0)
}

function Find-Engine {
    $e = $env:SIMCRATE_ENGINE
    if ($e) {
        if ($e -notin @("docker", "podman")) { Fail "SIMCRATE_ENGINE must be docker or podman" }
        if (-not (Test-Cmd $e @("compose", "version"))) { Fail "'$e compose' does not work" }
        return $e
    }
    if ((Test-Cmd "docker" @("compose", "version")) -and (Test-Cmd "docker" @("info"))) { return "docker" }
    if (Test-Cmd "podman" @("compose", "version")) { return "podman" }
    Fail ("Neither a running Docker with 'docker compose' (v2) nor Podman with 'podman compose' was found.`n" +
          "       Install Docker Desktop (https://docs.docker.com/desktop/) or Podman Desktop (https://podman-desktop.io/),`n" +
          "       start it, then run this script again.")
}

$Engine = Find-Engine

function Invoke-Compose { & $Engine compose -f compose.yml @args }

function Add-Result([bool] $ok, [string] $check, [string] $detail) {
    if ($ok) { $tag = "OK" } else { $tag = "FAIL"; $script:Failed++ }
    $line = "{0,-5} {1,-36} {2}" -f $tag, $check, $detail
    if ($ok) { Write-Host $line } else { Write-Host $line -ForegroundColor Red }
    $script:Results.Add($line)
}

function Write-Log([string] $text) { Add-Content -LiteralPath $Log -Value $text -Encoding UTF8 }

# runs a command, appends its output to setup.log, returns $true on exit code 0
function Invoke-Logged {
    param([string] $exe, [string[]] $cmdArgs)
    Write-Log ("===== {0} {1} ({2})" -f $exe, ($cmdArgs -join " "), (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    & $exe @cmdArgs 2>&1 | ForEach-Object { "$_" } | Add-Content -LiteralPath $Log -Encoding UTF8
    $code = $LASTEXITCODE
    $ErrorActionPreference = $prev
    return ($code -eq 0)
}

function Get-Sha256([string] $path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant()
}

# checksum of a base folder (16 hex digits), the same as base_hash in setup.sh
function Get-BaseHash([string] $dir) {
    $root = (Resolve-Path -LiteralPath $dir).Path
    $files = Get-ChildItem -LiteralPath $root -Recurse -File | Where-Object { $_.FullName -notmatch "__pycache__" }
    $rel = $files | ForEach-Object { "./" + $_.FullName.Substring($root.Length + 1).Replace("\", "/") }
    $sorted = [string[]] $rel
    [Array]::Sort($sorted, [StringComparer]::Ordinal)
    $sb = New-Object System.Text.StringBuilder
    foreach ($r in $sorted) {
        $h = Get-Sha256 (Join-Path $root $r.Substring(2))
        [void] $sb.Append("$h  $r`n")
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($sb.ToString()))
    return (($bytes | ForEach-Object { $_.ToString("x2") }) -join "").Substring(0, 16)
}

function Build-Base([string] $name) {
    $prefix = $env:SIMCRATE_IMAGES; if (-not $prefix) { $prefix = "localhost/simcrate" }
    $img = ($prefix.Substring(0, $prefix.LastIndexOf("/"))) + "/simcrate/" + $name + ":latest"
    $override = [Environment]::GetEnvironmentVariable("SIMCRATE_" + $name.ToUpperInvariant() + "_IMAGE")
    if ($override) { $img = $override }
    $want = Get-BaseHash "sims/$name/base"
    & $Engine image inspect $img *> $null
    if ($LASTEXITCODE -eq 0) {
        $have = & $Engine image inspect --format '{{ index .Config.Labels "org.simcrate.base" }}' $img 2>$null
        if ("$have".Trim() -eq $want) { Add-Result $true "Base image $name" "present ($img)"; return $true }
        Write-Host "Base image $img is from an older sims/$name/base - rebuilding ..."
    } elseif ($name -eq "gem5") { Write-Host "Building the gem5 base image from source (2-4 h) ..." }
    elseif ($name -eq "dramsys") { Write-Host "Building the DRAMSys base image from source (10-30 min) ..." }
    else { Write-Host "Building the $name base image ..." }
    $t0 = Get-Date
    if (Invoke-Logged $Engine @("build", "-t", $img, "--label", "org.simcrate.base=$want", "sims/$name/base")) {
        Add-Result $true "Base image $name" ("built in {0:0} s" -f ((Get-Date) - $t0).TotalSeconds); return $true
    }
    Add-Result $false "Base image $name" "build failed - see setup.log"; return $false
}

function Get-SlingshotMirror {
    $cfg = @{}
    Get-Content -LiteralPath "slingshot/fork.env" | Where-Object { $_ -match "^[A-Z0-9_]+=" } | ForEach-Object {
        $k, $v = $_ -split "=", 2; $cfg[$k] = $v.Trim() }
    $id = (Get-Sha256 "slingshot/lock.json").Substring(0, 12)
    $zip = "slingshot/mirror/slingshot-lib-$id.zip"
    if ((Test-Path -LiteralPath $zip) -and ((Get-Sha256 $zip) -eq $cfg["SLINGSHOT_LIB_SHA256"])) {
        Add-Result $true "Slingshot jar mirror" "present ($zip)"; return
    }
    $url = $cfg["SLINGSHOT_LIB_URL"].Replace("{id}", $id)
    New-Item -ItemType Directory -Force -Path "slingshot/mirror" | Out-Null
    Write-Host "Downloading the Slingshot jar mirror (56 MB) ..."
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $pp = $ProgressPreference; $ProgressPreference = "SilentlyContinue"
        Invoke-WebRequest -Uri $url -OutFile "$zip.part" -UseBasicParsing
        $ProgressPreference = $pp
        if ((Get-Sha256 "$zip.part") -eq $cfg["SLINGSHOT_LIB_SHA256"]) {
            Move-Item -Force -LiteralPath "$zip.part" -Destination $zip
            Add-Result $true "Slingshot jar mirror" "downloaded, SHA-256 checked"; return
        }
    } catch { Write-Log "mirror download: $_" }
    Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath "$zip.part"
    Add-Result $true "Slingshot jar mirror" "not available - the build fetches the jars from the update sites"
}

function Get-HubJson([string] $path) {
    $code = "import sys, urllib.request as u; sys.stdout.write(u.urlopen('http://127.0.0.1:8090/api/v1/$path', timeout=5).read().decode())"
    $out = & $Engine compose -f compose.yml exec -T hub python -c $code 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return ($out -join "`n")
}

function Get-Port([string] $yaml) {
    $m = Select-String -LiteralPath $yaml -Pattern "^port:\s*(\d+)" | Select-Object -First 1
    return $m.Matches[0].Groups[1].Value
}

function Invoke-Probe([string] $svc, [string] $level, [string] $port) {
    for ($i = 0; $i -le 12; $i++) {
        $out = & $Engine compose -f compose.yml exec -T $svc mlps-simhost --probe "127.0.0.1:$port" --level $level 2>&1 | ForEach-Object { "$_" }
        $ok = ($LASTEXITCODE -eq 0)
        if ($ok) { break }
        Start-Sleep -Seconds 5
    }
    Write-Log ($out -join "`n")
    $desc = ($out | Where-Object { $_ -like "Describe:*" } | Select-Object -First 1)
    Add-Result $ok "Probe $svc (127.0.0.1:$port)" "$desc"
}

function Test-DramsysReference {
    $ref = Get-Content -LiteralPath "sims/dramsys/test/harness-referenz.txt" | Where-Object { $_ -and -not $_.StartsWith("#") }
    $want = ($ref | ForEach-Object { ($_ -split " -> ", 2)[1] }) -join " "
    $cmds = (($ref | ForEach-Object { ($_ -split " -> ", 2)[0] }) + "QUIT") -join "`n"
    $got = $cmds | & $Engine compose -f compose.yml exec -T sim-dramsys sh -c "cd /opt/dramsys && timeout 120 bin/mlps-dramsys-harness configs/ddr3-example.json" 2>$null |
        Where-Object { $_ -match "^(PONG|TIME|ERR)" }
    $got = ($got -join " ")
    Add-Result ($got -eq $want) "DRAMSys answers = reference" $(if ($got) { $got } else { "no answer" })
}

function Invoke-Client([string[]] $clientArgs) {
    New-Item -ItemType Directory -Force -Path "results" | Out-Null
    $user = @(); if ($Engine -eq "podman") { $user = @("--user", "0:0") }
    & $Engine compose -f compose.yml --profile tools run --rm -T @user client @clientArgs
    return $LASTEXITCODE
}

function Write-Report([datetime] $start) {
    # each element in parentheses: the comma binds more tightly than +
    $rev = "unknown"; try { $r = (git rev-parse --short=12 HEAD 2>$null); if ($r) { $rev = "$r" } } catch { }
    $lines = @(
        ("SimCrate setup.ps1 - " + (Get-Date -Format "yyyy-MM-dd HH:mm")),
        ("Engine:   " + ((& $Engine --version) -join " ")),
        ("Revision: " + $rev),
        ("Host:     Windows " + [Environment]::OSVersion.Version + ", " + [Environment]::ProcessorCount + " cores"),
        ("Duration: {0:0} s" -f ((Get-Date) - $start).TotalSeconds),
        "", "Checks:") + $script:Results + @("")
    if ($script:Failed -eq 0) { $lines += "Result: all OK" } else { $lines += "Result: $($script:Failed) failed (details in setup.log)" }
    Set-Content -LiteralPath $Report -Value $lines -Encoding UTF8
    Write-Host ""; $lines | ForEach-Object { Write-Host $_ }
    if ($script:Failed -eq 0) {
        Write-Host ""
        Write-Host "Next steps:"
        Write-Host "  .\setup.ps1 example detailed --check repeat   the example client against another service"
        Write-Host "  .\setup.ps1 bench --quick                     a short run of the benchmark client"
        Write-Host "  .\setup.ps1 fingerprints                      fingerprints of all running services (compare with README)"
        Write-Host "  .\setup.ps1 status                            slots, leases and resources of the hub"
        Write-Host "  .\setup.ps1 down                              stop the services (images and data stay)"
    }
}

function Invoke-Setup {
    $start = Get-Date
    Set-Content -LiteralPath $Log -Value ("setup.ps1 " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss")) -Encoding UTF8
    Write-Host ("Engine: " + ((& $Engine --version) -join " "))
    if ($Quick) { $sims = @("sim-coarse") } else { $sims = @("sim-coarse", "sim-detailed", "sim-renode", "sim-dramsys") }
    if ($WithGem5) { $sims += "sim-gem5" }
    $profile = @(); if ($WithGem5) { $profile = @("--profile", "gem5") }

    foreach ($b in @("renode", "dramsys", "gem5")) {
        if ($sims -contains "sim-$b") { if (-not (Build-Base $b)) { $sims = $sims | Where-Object { $_ -ne "sim-$b" } } }
    }
    if ($sims -contains "sim-detailed") { Get-SlingshotMirror }

    $built = New-Object System.Collections.Generic.List[string]
    foreach ($svc in @("hub") + $sims) {
        $t0 = Get-Date
        $buildArgs = @("compose", "-f", "compose.yml") + $profile + @("build")
        if ($NoCache) { $buildArgs += "--no-cache" }
        if (Invoke-Logged $Engine ($buildArgs + $svc)) {
            Add-Result $true "Image $svc" ("{0:0} s" -f ((Get-Date) - $t0).TotalSeconds); $built.Add($svc)
        } else { Add-Result $false "Image $svc" "build failed - see setup.log" }
    }
    if (-not $built.Contains("hub")) { Write-Report $start; exit 1 }
    if ($built.Contains("sim-renode") -and $built.Contains("sim-dramsys")) { $built.Add("sim-renode-dramsys") }

    [void] (Invoke-Logged $Engine @("compose", "-f", "compose.yml", "--profile", "gem5", "down"))
    $up = Invoke-Logged $Engine (@("compose", "-f", "compose.yml") + $profile + @("up", "-d", "netns") + $built)
    Add-Result $up "Start services" "$($built.Count) containers"
    $hubOk = $false
    for ($i = 0; $i -lt 60; $i++) { if (Get-HubJson "info") { $hubOk = $true; break }; Start-Sleep -Seconds 2 }
    Add-Result $hubOk "Hub answers" $(if ($hubOk) { "$Hub/api/v1/status" } else { "no answer after 120 s" })
    if (-not $hubOk) { Write-Report $start; exit 1 }

    foreach ($svc in $built) {
        if ($svc -eq "sim-renode-dramsys") { Invoke-Probe $svc "renode_dramsys" (Get-Port "sims/composite/renode-dramsys.yaml") }
        elseif ($svc -like "sim-*") { $lvl = $svc.Substring(4); Invoke-Probe $svc $lvl (Get-Port "sims/$lvl/simhost.yaml") }
    }
    if ($built.Contains("sim-dramsys")) { Test-DramsysReference }

    Write-Host "Running the example client against coarse (FMI 3.0 over gRPC, state moved to a second slot) ..."
    New-Item -ItemType Directory -Force -Path "results" | Out-Null
    $user = @(); if ($Engine -eq "podman") { $user = @("--user", "0:0") }
    $out = & $Engine compose -f compose.yml --profile tools run --rm -T @user client /opt/simcrate/examples/fmi_client.py --hub $Hub --level coarse --check reference 2>&1 | ForEach-Object { "$_" }
    $ok = ($LASTEXITCODE -eq 0)
    Write-Log ($out -join "`n"); $out | ForEach-Object { Write-Host "  $_" }
    $check = ($out | Where-Object { $_ -like "check *" } | Select-Object -First 1)
    $verdict = "no result"; if ($check) { $verdict = ($check -split " -> ", 2)[1] }
    $fp = ($out | Where-Object { $_ -like "fingerprint *" } | Select-Object -First 1)
    if ($fp) { $fp = ($fp -replace "^fingerprint\s+", ""); if ($fp.Length -gt 12) { $fp = $fp.Substring(0, 12) } } else { $fp = "?" }
    Add-Result $ok "Example client coarse = reference" "$verdict (fingerprint $fp...)"
    Write-Report $start
    if ($script:Failed -ne 0) { exit 1 }
}

switch ($Command) {
    "setup" { Invoke-Setup }
    "example" {
        $level = "coarse"; $rest = @($Rest)
        if ($rest.Count -gt 0 -and -not $rest[0].StartsWith("-")) { $level = $rest[0]; $rest = @($rest | Select-Object -Skip 1) }
        if ($rest -notcontains "--check") { if ($level -eq "coarse") { $rest = @("--check", "reference") + $rest } else { $rest = @("--check", "repeat") + $rest } }
        exit (Invoke-Client (@("/opt/simcrate/examples/fmi_client.py", "--hub", $Hub, "--level", $level) + $rest))
    }
    "bench" {
        $stamp = Get-Date -Format "yyyy-MM-dd-HHmmss"
        $rc = Invoke-Client (@("/opt/simcrate/examples/client_bench.py", "--hub", $Hub, "--out", "/out/bench-$stamp") + $Rest)
        Write-Host "Results: results\bench-$stamp\"
        exit $rc
    }
    "fingerprints" {
        New-Item -ItemType Directory -Force -Path "results" | Out-Null
        $lines = @()
        foreach ($lvl in @("coarse", "detailed", "dramsys", "renode", "renode_dramsys", "gem5")) {
            $check = "repeat"; if ($lvl -eq "coarse") { $check = "reference" }
            $user = @(); if ($Engine -eq "podman") { $user = @("--user", "0:0") }
            $o = & $Engine compose -f compose.yml --profile tools run --rm -T @user client /opt/simcrate/examples/fmi_client.py --hub $Hub --level $lvl --jobs 300 --seed 1 --check $check --wait 30 2>&1 | ForEach-Object { "$_" }
            $fp = ($o | Where-Object { $_ -like "fingerprint *" } | Select-Object -First 1)
            if ($fp) { $fp = $fp -replace "^fingerprint\s+", "" } else { $fp = "(service not running)" }
            $chk = ($o | Where-Object { $_ -like "check *" } | Select-Object -First 1)
            $verdict = ""; if ($chk) { $verdict = ($chk -split " -> ", 2)[1] }
            $line = "{0,-15} {1} {2}" -f $lvl, $fp, $verdict
            Write-Host $line; $lines += $line
        }
        Set-Content -LiteralPath "results/fingerprints.txt" -Value $lines -Encoding ASCII
        Write-Host "Written: results\fingerprints.txt"
    }
    "status" {
        $j = Get-HubJson "status"
        if (-not $j) { Fail "hub not reachable - is the stack running (.\setup.ps1)?" }
        $j | ConvertFrom-Json | ConvertTo-Json -Depth 10
    }
    "logs" { Invoke-Compose logs --tail 100 @Rest }
    "down" { Invoke-Compose --profile gem5 --profile tools down }
    default { Fail "unknown command: $Command (setup, example, bench, fingerprints, status, logs, down)" }
}
