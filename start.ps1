param(
    [switch]$Setup,
    [switch]$Prepare,
    [switch]$Preview,
    [switch]$Quote,
    [switch]$Stop,
    [switch]$ReplaceKey,
    [ValidateRange(1, 90)][int]$MaxMinutes,
    [string]$Only
)

$ErrorActionPreference = 'Stop'
$vault = Join-Path $env:LOCALAPPDATA 'Dispersed Artist Toolkit'
$credentialPath = Join-Path $vault 'credentials.xml'
$settingsPath = Join-Path $vault 'triposplat.json'
$identityPath = Join-Path $vault 'worker_ed25519'
$runtime = Join-Path $vault 'python/Scripts/python.exe'
$controller = Join-Path $PSScriptRoot 'controller/run.py'
$keyPage = 'https://console.dispersed.com/keys'
$flags = @('--root', $PSScriptRoot, '--settings', $settingsPath)
if ($MaxMinutes) { $flags += @('--max-minutes', "$MaxMinutes") }
if ($Only) { $flags += @('--only', $Only) }

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "The previous step returned exit code $LASTEXITCODE."
    }
}

function Initialize-Runtime {
    foreach ($program in @('ssh.exe', 'scp.exe', 'ssh-keygen.exe')) {
        if (-not (Get-Command $program -ErrorAction SilentlyContinue)) {
            throw 'Install the Windows OpenSSH Client, then run setup again.'
        }
    }
    if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) {
        $python = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $python) { throw 'Install 64-bit Python 3.11 or later and add it to PATH.' }
        Invoke-Checked $python.Source @('-c', "import sys, struct; sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 1)")
        Invoke-Checked $python.Source @('-m', 'venv', (Join-Path $vault 'python'))
    }
    $pillowVersion = & $runtime -c "from importlib.util import find_spec; print(__import__('PIL').__version__ if find_spec('PIL') else '')"
    if ($pillowVersion -ne '12.3.0') {
        Invoke-Checked $runtime @('-m', 'pip', 'install', '--disable-pip-version-check', '--index-url',
            'https://pypi.org/simple', '--only-binary=:all:', '-r', (Join-Path $PSScriptRoot 'controller/requirements.txt'))
    }
    Invoke-Checked $runtime (@($controller) + $flags + '--prepare')
}

function Set-UpConnection {
    Initialize-Runtime
    $needsKey = $ReplaceKey -or -not (Test-Path -LiteralPath $credentialPath -PathType Leaf)
    if ($needsKey) {
        Write-Host ''
        Write-Host '1. Sign in to Dispersed in your browser with your OTOY account.'
        Write-Host '2. In API Keys, choose Create API Key and the Compute Consumer preset. Enable Compute Offers - Read.'
        Write-Host '3. Copy both values, then return here. Dispersed shows the secret key once.'
        Write-Host "Opening $keyPage"
        try {
            Start-Process $keyPage
        } catch {
            Write-Host "Open $keyPage in your browser to continue."
        }
        Write-Host ''
    }
    $saved = $null
    $previousIp = $null
    if (Test-Path -LiteralPath $settingsPath -PathType Leaf) {
        $saved = Get-Content -LiteralPath $settingsPath -Raw | ConvertFrom-Json
        $previousIp = $saved.allowed_ips[0]
    }
    Write-Host 'SSH access is limited to your current public IPv4 address.'
    Write-Host 'If you need to look it up, open https://api.ipify.org in your browser.'
    if ($previousIp) { Write-Host "Saved address $previousIp. Press Enter to keep it." }
    $ip = (Read-Host 'Public IPv4').Trim()
    if (-not $ip) { $ip = $previousIp }
    if (-not $ip) { throw 'Enter your public IPv4 address.' }
    Invoke-Checked $runtime @($controller, '--validate-ip', $ip)

    if ($needsKey) {
        $public = (Read-Host 'API public key (pk_...)').Trim()
        $secret = Read-Host 'API secret key (sk_...)' -AsSecureString
        if ($public -notmatch '^pk_.+' -or $secret.Length -lt 4) { throw 'Enter the public and secret key pair.' }
        $credential = [PSCredential]::new($public, $secret)
    } else {
        $credential = Import-Clixml -LiteralPath $credentialPath
    }

    $env:DISPERSED_PUBLIC_KEY = $credential.UserName
    $env:DISPERSED_SECRET_KEY = $credential.GetNetworkCredential().Password
    Invoke-Checked $runtime (@($controller) + $flags + '--check')
    if (-not (Test-Path -LiteralPath $identityPath -PathType Leaf)) {
        $sshKeygen = (Get-Command ssh-keygen.exe).Source
        Invoke-Checked $sshKeygen @('-q', '-t', 'ed25519', '-N', '""', '-C', 'dispersed-artist-toolkit', '-f', $identityPath)
    }
    if (-not (Test-Path -LiteralPath ($identityPath + '.pub') -PathType Leaf)) {
        throw 'The SSH public key is missing. Restore the toolkit key pair before continuing.'
    }

    $settings = [ordered]@{
        identity_path = $identityPath
        allowed_ips = @($ip)
        selection_version = 2
        gpu_label = $null
        max_hourly_rate_usd = $null
        min_vram_gib = 12
        max_gpu_count = 4
        offer_wait_seconds = 120
        assignment_attempts = 4
        assignment_timeout_seconds = 120
        max_minutes = 90
    }
    if ($saved) {
        foreach ($name in @('gpu_label', 'min_vram_gib', 'max_gpu_count', 'offer_wait_seconds', 'assignment_attempts', 'assignment_timeout_seconds', 'max_minutes', 'region_code', 'ssh_username')) {
            if ($saved.PSObject.Properties[$name]) { $settings[$name] = $saved.$name }
        }
        if ($saved.PSObject.Properties['max_hourly_rate_usd']) {
            $settings.max_hourly_rate_usd = $saved.max_hourly_rate_usd
        } elseif ($saved.PSObject.Properties['rate_limit_eur_per_hour'] -and $saved.rate_limit_eur_per_hour -ne 0.20) {
            $settings.max_hourly_rate_usd = $saved.rate_limit_eur_per_hour
        }
        if (-not $saved.selection_version -and $settings.gpu_label -eq 'NVIDIA RTX 3090') {
            $settings.gpu_label = $null
        }
    }
    $tempCredential = "$credentialPath.$([Guid]::NewGuid().ToString('N')).tmp"
    $tempSettings = "$settingsPath.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        $credential | Export-Clixml -LiteralPath $tempCredential
        $settings | ConvertTo-Json | Set-Content -LiteralPath $tempSettings -Encoding UTF8
        Move-Item -LiteralPath $tempCredential -Destination $credentialPath -Force
        Move-Item -LiteralPath $tempSettings -Destination $settingsPath -Force
    } finally {
        Remove-Item -LiteralPath $tempCredential, $tempSettings -ErrorAction SilentlyContinue
    }
    Write-Host 'Setup complete. Double-click Run Dispersed.bat to start a batch.'
}

try {
    if (@($Setup, $Prepare, $Preview, $Quote, $Stop).Where({ $_ }).Count -gt 1) {
        throw 'Choose one launcher mode at a time.'
    }
    if ($ReplaceKey -and -not $Setup) { throw 'Use -ReplaceKey with the setup launcher.' }
    if ($Setup) { Set-UpConnection; exit 0 }
    if ($Prepare) { Initialize-Runtime; exit 0 }
    $runtimeReady = Test-Path -LiteralPath $runtime -PathType Leaf
    $connectionSaved = (Test-Path -LiteralPath $credentialPath -PathType Leaf) -and
        (Test-Path -LiteralPath $settingsPath -PathType Leaf)
    if (-not $Preview -and -not $Stop -and (-not $runtimeReady -or -not $connectionSaved)) {
        Write-Host 'First run. Set up your Dispersed connection once.'
        Set-UpConnection
        exit 0
    }
    if (-not $runtimeReady) {
        if ($Preview) { Initialize-Runtime }
        else { throw 'Open Set up Dispersed first.' }
    }
    if ($Preview) {
        & $runtime $controller @flags --preview
        exit $LASTEXITCODE
    }
    $needsAuth = -not $Stop -or (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'processing/.dispersed-active.json'))
    if ($needsAuth) {
        if (-not $connectionSaved) {
            throw 'Open Set up Dispersed to save your API connection and SSH settings.'
        }
        $credential = Import-Clixml -LiteralPath $credentialPath
        $env:DISPERSED_PUBLIC_KEY = $credential.UserName
        $env:DISPERSED_SECRET_KEY = $credential.GetNetworkCredential().Password
    }
    if ($Stop) { $flags += '--stop' }
    if ($Quote) { $flags += '--quote' }
    & $runtime $controller @flags
    exit $LASTEXITCODE
} catch {
    [Console]::Error.WriteLine("Dispersed: " + $_.Exception.Message)
    exit 1
} finally {
    Remove-Item Env:DISPERSED_PUBLIC_KEY, Env:DISPERSED_SECRET_KEY -ErrorAction SilentlyContinue
}
