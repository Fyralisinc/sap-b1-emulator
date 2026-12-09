<#
.SYNOPSIS
Runs a read-only native SAP Business One DI API smoke check.
.DESCRIPTION
Run on Windows with the installed SAPbobsCOM client and a PowerShell process
of the same bitness. Use an approved test company and a read-only SAP account.
The connection uses SLD-managed database credentials. The probe reports JSON
without server addresses, account details, document keys, or vendor messages.
.PARAMETER ProbeRegistration
Activate and release the COM component without connecting to a company.
.PARAMETER PurchaseOrderDocEntry
Optional DocEntry of an existing purchase order in the test company.
.PARAMETER PurchaseReceiptDocEntry
Optional DocEntry of an existing goods receipt PO in the test company.
.PARAMETER PurchaseInvoiceDocEntry
Optional DocEntry of an existing A/P invoice in the test company.
.EXAMPLE
powershell.exe -NoProfile -STA -File .\scripts\check_di_api.ps1 -ProbeRegistration
.EXAMPLE
powershell.exe -NoProfile -STA -File .\scripts\check_di_api.ps1 -PurchaseOrderDocEntry 42
.NOTES
For a connected run, set B1_DI_SERVER, B1_DI_SLD_SERVER, B1_DI_DB_SERVER_TYPE
(the numeric BoDataServerTypes SDK value), B1_DI_COMPANY, and B1_DI_USER.
The password is prompted securely unless B1_DI_PASSWORD is set.
Exit codes are 0 for completed checks, 1 for a failed probe, and 2 for setup.
This uses Windows DI API COM. The emulator exposes HTTP Service Layer routes.
#>
[CmdletBinding()]
param(
    [switch] $ProbeRegistration,
    [ValidateRange(1, 2147483647)] [int] $PurchaseOrderDocEntry,
    [ValidateRange(1, 2147483647)] [int] $PurchaseReceiptDocEntry,
    [ValidateRange(1, 2147483647)] [int] $PurchaseInvoiceDocEntry
)

$ErrorActionPreference = 'Stop'

function Get-ProbeHResult($ErrorRecord) {
    return $ErrorRecord.Exception.GetBaseException().HResult
}

function Set-DiCompanyPassword($Company, [string] $Password) {
    if ($Password) {
        $Company.Password = $Password
    } else {
        $securePassword = Read-Host 'SAP Business One password' -AsSecureString
        try {
            if ($securePassword.Length -eq 0) {
                throw 'A Business One password is required.'
            }
            $passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($securePassword)
            try {
                $Company.Password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer)
            } finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
            }
        } finally {
            $securePassword.Dispose()
        }
    }
}

function Test-DiDocument($Company, [int] $ObjectType, [int] $DocEntry, $Check) {
    $document = $null
    $lines = $null
    try {
        $Check.stage = 'get_business_object'
        $document = $Company.GetBusinessObject($ObjectType)
        $Check.stage = 'get_by_key'
        if (-not $document.GetByKey($DocEntry)) {
            $Check.sap_error_code = $Company.GetLastErrorCode()
            $Check.status = 'fail'
            return
        }
        $Check.stage = 'read_document'
        $lines = $document.Lines
        $Check.line_count = [int] $lines.Count
        if ([int] $document.DocEntry -ne $DocEntry -or $Check.line_count -lt 1) {
            $Check.status = 'fail'
            return
        }
        $Check.status = 'pass'
    } catch {
        $Check.status = 'fail'
        $Check.hresult = Get-ProbeHResult $_
    } finally {
        foreach ($object in @($lines, $document)) {
            if ($null -ne $object) {
                try {
                    [void] [Runtime.InteropServices.Marshal]::FinalReleaseComObject($object)
                } catch {
                    $Check.status = 'fail'
                    $Check.cleanup_hresult = Get-ProbeHResult $_
                }
            }
        }
    }
}

function Invoke-DiProbe($Report, $ReadChecks) {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        $Report.outcome = 'unsupported_platform'
        return 2
    }
    if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
        $Report.outcome = 'requires_sta'
        return 2
    }
    if ($ProbeRegistration -and ($ReadChecks.Values | Where-Object { $_.entry })) {
        $Report.outcome = 'registration_mode_disallows_document_keys'
        return 2
    }

    [int] $serverType = 0
    if (-not $ProbeRegistration) {
        $required = 'B1_DI_SERVER', 'B1_DI_SLD_SERVER', 'B1_DI_DB_SERVER_TYPE', 'B1_DI_COMPANY', 'B1_DI_USER'
        $missing = @($required | Where-Object { [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($_)) })
        if ($missing.Count -gt 0) {
            $Report.outcome = 'missing_configuration'
            $Report.missing_environment = $missing
            return 2
        }
        if (-not [int]::TryParse($env:B1_DI_DB_SERVER_TYPE, [ref] $serverType) -or $serverType -le 0) {
            $Report.outcome = 'invalid_db_server_type'
            return 2
        }
    }

    $company = $null
    $connected = $false
    $result = 1
    $Report.stage = 'activate_com'
    try {
        $company = New-Object -ComObject SAPbobsCOM.Company -WarningAction SilentlyContinue
        $Report.com_activation = 'pass'
        if ($ProbeRegistration) {
            $Report.outcome = 'pass'
            $result = 0
        } else {
            $Report.stage = 'configure_connection'
            $company.Server = $env:B1_DI_SERVER
            $company.SLDServer = $env:B1_DI_SLD_SERVER
            $company.DbServerType = $serverType
            $company.CompanyDB = $env:B1_DI_COMPANY
            $company.UserName = $env:B1_DI_USER
            $company.UseTrusted = $false
            $Report.stage = 'set_credentials'
            Set-DiCompanyPassword $company $env:B1_DI_PASSWORD

            $Report.stage = 'connect'
            $connectCode = [int] $company.Connect()
            if ($connectCode -ne 0) {
                $Report.connection = 'fail'
                $Report.sap_error_code = $connectCode
                $Report.outcome = 'connection_failed'
            } else {
                $connected = $true
                $Report.connection = 'pass'
                $Report.stage = 'read_version'
                $Report.company_database_version = [int] $company.Version
                $Report.stage = 'read_documents'
                $result = 0
                foreach ($name in $ReadChecks.Keys) {
                    $fixture = $ReadChecks[$name]
                    if ($fixture.entry) {
                        Test-DiDocument $company $fixture.type $fixture.entry $Report.checks[$name]
                        if ($Report.checks[$name].status -eq 'fail') {
                            $result = 1
                        }
                    }
                }
                $Report.outcome = if ($result -eq 0) { 'pass' } else { 'document_check_failed' }
            }
        }
    } catch {
        $Report.hresult = Get-ProbeHResult $_
        switch ($Report.stage) {
            'activate_com' {
                $Report.com_activation = 'fail'
                $Report.outcome = 'com_activation_failed'
                $result = 2
            }
            'set_credentials' {
                $Report.outcome = 'credential_setup_failed'
                $result = 2
            }
            'connect' {
                $Report.connection = 'fail'
                $Report.outcome = 'connection_failed'
            }
            default {
                $Report.outcome = 'probe_failed'
                $result = 1
            }
        }
    } finally {
        if ($connected) {
            try {
                [void] $company.Disconnect()
                $Report.disconnect = 'pass'
            } catch {
                $Report.disconnect = 'fail'
                $Report.disconnect_hresult = Get-ProbeHResult $_
                $result = 1
            }
        }
        if ($null -ne $company) {
            try {
                [void] [Runtime.InteropServices.Marshal]::FinalReleaseComObject($company)
            } catch {
                $Report.release_hresult = Get-ProbeHResult $_
                $result = 1
            }
        }
        if ($result -ne 0 -and $Report.outcome -eq 'pass') {
            $Report.outcome = 'cleanup_failed'
        }
    }
    return $result
}

# SAP SDK BoObjectTypes values for oPurchaseOrders, oPurchaseDeliveryNotes, and oPurchaseInvoices.
$readChecks = [ordered] @{
    purchase_order = @{ type = 22; entry = $PurchaseOrderDocEntry }
    purchase_receipt = @{ type = 20; entry = $PurchaseReceiptDocEntry }
    purchase_invoice = @{ type = 18; entry = $PurchaseInvoiceDocEntry }
}
$report = [ordered] @{
    schema_version = 1
    protocol = 'di-api-com'
    mode = if ($ProbeRegistration) { 'registration' } else { 'company' }
    process_bitness = [IntPtr]::Size * 8
    outcome = 'not_run'
    com_activation = 'not_run'
    connection = 'not_run'
    disconnect = 'not_run'
    checks = [ordered] @{}
}
foreach ($name in $readChecks.Keys) {
    $status = if ($readChecks[$name].entry) { 'not_run' } else { 'skip' }
    $report.checks[$name] = [ordered] @{ status = $status }
}

$exitCode = Invoke-DiProbe $report $readChecks
$report | ConvertTo-Json -Depth 5
exit $exitCode
