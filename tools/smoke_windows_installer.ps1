param(
    [string]$Installer = "dist\CRM_Local-Setup.exe"
)

$ErrorActionPreference = "Stop"
$installerPath = (Resolve-Path $Installer).Path
$existing = Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*" -ErrorAction SilentlyContinue |
    Where-Object DisplayName -eq "CRM Local"
if ($existing) { throw "Run the installer smoke check from a clean Windows user account." }
$root = Join-Path ([IO.Path]::GetTempPath()) ("crm-smoke-" + [guid]::NewGuid())
$program = Join-Path $root "app"
$originalAppData = $env:APPDATA
$originalPort = $env:PORT
$originalMigrations = $env:CRM_APPLY_MIGRATIONS
$process = $null

function Start-Crm {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    try {
        $env:PORT = [string]$listener.LocalEndpoint.Port
    } finally {
        $listener.Stop()
    }
    $script:base = "http://127.0.0.1:$env:PORT"
    $script:process = Start-Process (Join-Path $program "CRM_Local.exe") -PassThru
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        if ($script:process.HasExited) {
            throw "Installed CRM exited before opening its local server (code $($script:process.ExitCode))."
        }
        try {
            if ((Invoke-RestMethod "$base/api/health" -TimeoutSec 2).ok) { return }
        } catch {
            Start-Sleep -Milliseconds 400
        }
    }
    throw "Installed CRM did not serve its health endpoint within 60 seconds."
}

function Stop-Crm {
    if ($script:process -and -not $script:process.HasExited) {
        # PyInstaller runs a parent bootloader plus the application process.
        & taskkill.exe /PID $script:process.Id /T /F | Out-Null
        $script:process.WaitForExit()
    }
    $script:process = $null
}

try {
    New-Item -ItemType Directory -Path $root | Out-Null
    $env:APPDATA = Join-Path $root "profile"
    Remove-Item Env:\CRM_APPLY_MIGRATIONS -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $env:APPDATA | Out-Null

    $setup = Start-Process $installerPath -ArgumentList @(
        "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
        ('/DIR="{0}"' -f $program), ('/LOG="{0}"' -f (Join-Path $root "setup.log"))
    ) -PassThru -Wait
    if ($setup.ExitCode -ne 0) {
        Get-Content (Join-Path $root "setup.log") -Tail 40 -ErrorAction SilentlyContinue
        throw "Installer exited with code $($setup.ExitCode)."
    }

    Start-Crm
    if ((Invoke-WebRequest "$base/").Content -notmatch "CRM Local") { throw "Missing application shell." }
    if ((Invoke-WebRequest "$base/static/app.js").StatusCode -ne 200) { throw "Missing packaged JS." }
    if ((Invoke-RestMethod "$base/api/settings").mode -ne "local_only") { throw "Fresh profile must default to offline extraction." }

    $file = Join-Path $root "smoke.eml"
    @(
        "From: Audit Contact <audit@example.com>",
        "To: review@example.com",
        "Cc: team@example.com",
        "Bcc: archive@example.com",
        "Subject: Offline installer smoke check",
        "",
        "Regards,",
        "Audit Contact"
    ) | Set-Content -Path $file -Encoding ascii

    # Simulate a browser interruption after the first batch and restart the service.
    $import = & curl.exe --fail --silent --show-error --max-time 30 -F "total=2" -F "files=@$file" "$base/api/queue"
    if ($LASTEXITCODE -ne 0) { throw "Offline upload failed." }
    $token = ($import | ConvertFrom-Json).token
    $second = Start-Process (Join-Path $program "CRM_Local.exe") -PassThru
    if (-not $second.WaitForExit(30000)) {
        & taskkill.exe /PID $second.Id /T /F | Out-Null
        throw "Second launch did not reuse the existing CRM server."
    }
    if ($second.ExitCode -ne 0) { throw "Second launch failed." }
    Stop-Crm
    Start-Crm
    $queue = Invoke-RestMethod "$base/api/queue"
    if ($queue.token -ne $token -or $queue.received -ne 1) { throw "Upload did not survive restart." }
    Invoke-RestMethod "$base/api/queue/$token/resume" -Method Post | Out-Null
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Milliseconds 200
        $result = Invoke-RestMethod "$base/api/queue"
    } while ($result.state -eq "running" -and (Get-Date) -lt $deadline)
    if ($result.completed -ne 1) { throw "Offline EML extraction failed." }

    $roles = @{ "audit@example.com" = "From"; "review@example.com" = "To";
                "team@example.com" = "Cc"; "archive@example.com" = "Bcc" }
    if ($result.counts.new -ne 4) { throw "Automatic import did not save all four mailboxes." }
    $contacts = (Invoke-RestMethod "$base/api/contacts").rows
    foreach ($address in $roles.Keys) {
        $person = @($contacts | Where-Object { $_.email_primary -eq $address })
        if ($person.Count -ne 1) { throw "Missing or duplicated approved mailbox: $address" }
        $source = (Invoke-RestMethod "$base/api/contacts/$($person[0].id)").email_sources[0]
        if ($source.email_role -ne $roles[$address]) { throw "Wrong email role for $address" }
    }
    $contact = $contacts | Where-Object { $_.email_primary -eq "audit@example.com" }
    $details = Invoke-RestMethod "$base/api/contacts/$($contact.id)"
    if ($details.email_primary -ne "audit@example.com" -or
        $details.email_sources[0].to_emails -notmatch "review@example.com" -or
        $details.email_sources[0].cc_emails -notmatch "team@example.com" -or
        $details.email_sources[0].bcc_emails -notmatch "archive@example.com") {
        throw "The approved contact or its email provenance is incomplete."
    }
    $export = Join-Path $root "contacts.xlsx"
    Invoke-WebRequest "$base/api/contacts/export" -OutFile $export
    if ((Get-Item $export).Length -le 0) { throw "Excel export is empty." }

    Stop-Crm
    Start-Crm
    if ((Invoke-RestMethod "$base/api/contacts/$($contact.id)").email_primary -ne "audit@example.com") {
        throw "The contact did not survive restart."
    }
    Stop-Crm

    $removed = Start-Process (Join-Path $program "unins000.exe") -ArgumentList @(
        "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"
    ) -PassThru -Wait
    if ($removed.ExitCode -ne 0 -or (Test-Path (Join-Path $program "CRM_Local.exe"))) {
        throw "Installed application was not removed successfully."
    }
    if (-not (Test-Path (Join-Path $env:APPDATA "CRM_Local\crm.db"))) {
        throw "Uninstall removed the CRM database."
    }
    Write-Host "Windows installer smoke passed: install, launch, automatic import, export, restart, uninstall."
} finally {
    Stop-Crm
    $env:APPDATA = $originalAppData
    $env:PORT = $originalPort
    $env:CRM_APPLY_MIGRATIONS = $originalMigrations
    if (Test-Path $root) { Remove-Item $root -Recurse -Force }
}
