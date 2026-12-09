<#
.SYNOPSIS
Checks native Windows Automation activation and a read through B1Emu.Company.
.DESCRIPTION
Run with Windows PowerShell after registering the emulator bridge. The
supplied DocEntry must identify an existing disposable fixture document.
The probe performs reads and uses a password from B1EMU_DI_PASSWORD or a secure prompt.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $ServiceLayerUrl,
    [Parameter(Mandatory = $true)] [string] $CertificateFile,
    [Parameter(Mandatory = $true)] [string] $CompanyDB,
    [Parameter(Mandatory = $true)] [string] $UserName,
    [ValidateSet(13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 59, 60)] [int] $ObjectType = 22,
    [Parameter(Mandatory = $true)] [ValidateRange(1, 2147483647)] [int] $DocEntry,
    [switch] $CheckRecordset
)

$ErrorActionPreference = 'Stop'
$report = [ordered]@{ activation = 'not_run'; connection = 'not_run'; document = 'not_run'; recordset = 'not_run' }
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    $report.outcome = 'unsupported_platform'
    $report | ConvertTo-Json
    exit 2
}

$stage = 'activation'
$company = $document = $lines = $records = $fields = $field = $null
$connected = $false
$exitCode = 1
try {
    $company = New-Object -ComObject B1Emu.Company
    $report[$stage] = 'pass'
    $stage = 'connection'
    $company.ServiceLayerUrl = $ServiceLayerUrl
    $company.CertificateFile = $CertificateFile
    $company.CompanyDB = $CompanyDB
    $company.UserName = $UserName
    if ($env:B1EMU_DI_PASSWORD) {
        $company.Password = $env:B1EMU_DI_PASSWORD
    } else {
        $password = Read-Host 'Emulator company password' -AsSecureString
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($password)
        try {
            $company.Password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        } finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        }
    }
    $code = $company.Connect()
    if ($code -ne 0) {
        $report.error_code = [int] $code
        throw 'Unable to connect to the emulator.'
    }
    $connected = $true
    $report[$stage] = 'pass'
    $stage = 'document'
    $document = $company.GetBusinessObject($ObjectType)
    if (-not $document.GetByKey($DocEntry) -or $document.DocEntry -ne $DocEntry) {
        $report.error_code = [int] $company.GetLastErrorCode()
        throw 'The document lookup did not return the supplied key.'
    }
    $lines = $document.Lines
    if ($lines.Count -lt 1) { throw 'The document has no lines.' }
    $lines.SetCurrentLine(0)
    $report.line_count = [int] $lines.Count
    $report[$stage] = 'pass'
    if ($CheckRecordset) {
        $stage = 'recordset'
        $records = $company.GetBusinessObject(300)
        $records.DoQuery('SELECT COUNT(*) AS ItemCount FROM OITM')
        $fields = $records.Fields
        $field = $fields.Item('ItemCount')
        if ($records.RecordCount -ne 1 -or $field.Value -lt 1) { throw 'The reporting snapshot has no items.' }
        $report[$stage] = 'pass'
    }
    $report.outcome = 'pass'
    $exitCode = 0
} catch {
    $report[$stage] = 'fail'
    $report.outcome = 'failed'
    $report.hresult = $_.Exception.GetBaseException().HResult
} finally {
    if ($connected) {
        try {
            if ($company.Disconnect() -ne 0) { throw 'The company did not disconnect.' }
        } catch {
            $report.outcome = 'cleanup_failed'
            $exitCode = 1
        }
    }
    foreach ($object in @($field, $fields, $records, $lines, $document, $company)) {
        if ($null -ne $object -and [Runtime.InteropServices.Marshal]::IsComObject($object)) {
            try {
                [void] [Runtime.InteropServices.Marshal]::FinalReleaseComObject($object)
            } catch {
                $report.outcome = 'cleanup_failed'
                $exitCode = 1
            }
        }
    }
}
$report | ConvertTo-Json
exit $exitCode
