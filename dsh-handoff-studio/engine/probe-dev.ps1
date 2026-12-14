#!/usr/bin/env pwsh
<#
  dev read-only probe: fetch payment detail plus two list filters, emit structured facts.

  Why this script exists:
    The session file usually stores a FULL Set-Cookie string (with max-age/path/
    HttpOnly/SameSite), not a Cookie request header. Pasting the whole string into
    a Cookie header always yields 401 -- that is a header-format bug, not necessarily
    an expired session. This script keeps only the first `name=value` segment.

  Discipline:
    - Read-only. No write endpoints are called.
    - Never prints or persists the cookie value.
    - On 401 it stops after detail; no retry loops.

  NOTE: keep this file pure ASCII. Windows PowerShell reads .ps1 as ANSI unless a
  BOM is present, so non-ASCII text here would corrupt string quoting.
#>
param(
  [string]$Base = "https://api.dropspot.lunaxtech.dev",
  [string]$SecretFile = "D:\handoff\store-github\.handoff-run\secrets\saas-test-session",
  [string]$OutFile = "D:\handoff\engine\dsh-handoff-studio\probe-result.json",
  [int]$PaymentId = 86,
  [string]$Keyword = "24495365"
)

$ErrorActionPreference = "Stop"

function Get-CookieHeader {
  param([string]$Path)
  if (-not (Test-Path $Path)) { return $null }
  $raw = ([System.IO.File]::ReadAllText($Path)).Trim()
  if (-not $raw) { return $null }
  # Set-Cookie string: keep only the first name=value segment, drop attributes
  $first = ($raw -split ';')[0].Trim()
  if (-not $first) { return $null }
  if ($first -notmatch '=') { return "saas-test-session=$first" }
  return $first
}

function Invoke-Probe {
  param([string]$Method, [string]$Url, [string]$Cookie, [string]$Body)
  $headers = @{ Cookie = $Cookie; Accept = "application/json" }
  $callArgs = @{
    Uri             = $Url
    Method          = $Method
    Headers         = $headers
    UseBasicParsing = $true
    TimeoutSec      = 30
  }
  if ($Body) {
    $callArgs.Body = $Body
    $callArgs.ContentType = "application/json; charset=utf-8"
  }
  try {
    $resp = Invoke-WebRequest @callArgs
    $text = $resp.Content
    $json = $null
    try { $json = $text | ConvertFrom-Json } catch { }
    return [pscustomobject]@{ Http = [int]$resp.StatusCode; Json = $json; Text = $text; Error = $null }
  } catch {
    $code = 0
    $text = ""
    if ($_.Exception.Response) {
      $code = [int]$_.Exception.Response.StatusCode
      try {
        $stream = $_.Exception.Response.GetResponseStream()
        if ($stream) {
          $reader = New-Object System.IO.StreamReader($stream)
          $text = $reader.ReadToEnd()
        }
      } catch { }
    }
    return [pscustomobject]@{ Http = $code; Json = $null; Text = $text; Error = $_.Exception.Message }
  }
}

function Get-Rows {
  param($Probe)
  if (-not $Probe -or -not $Probe.Json) { return @() }
  $j = $Probe.Json
  $names = @()
  if ($j -is [pscustomobject]) { $names = $j.PSObject.Properties.Name }
  foreach ($name in @("data", "result")) {
    if ($names -contains $name) {
      $node = $j.$name
      if ($node -is [pscustomobject]) {
        $inner = $node.PSObject.Properties.Name
        if ($inner -contains "list") { return @($node.list) }
        if ($inner -contains "rows") { return @($node.rows) }
        if ($inner -contains "items") { return @($node.items) }
      }
      if ($node -is [array]) { return @($node) }
    }
  }
  if ($names -contains "list") { return @($j.list) }
  return @()
}

$cookie = Get-CookieHeader -Path $SecretFile
if (-not $cookie) {
  Write-Output "NO_COOKIE: cannot read session file $SecretFile"
  exit 2
}
$cookieName = ($cookie -split '=')[0]
Write-Output ("cookie header : {0}=<redacted> (len={1})" -f $cookieName, $cookie.Length)

# 1) version
$ver = Invoke-Probe -Method GET -Url "$Base/version" -Cookie $cookie
$sha = $null
if ($ver.Json -and $ver.Json.sha) { $sha = $ver.Json.sha }
Write-Output ("GET  /version             -> {0}  sha={1}" -f $ver.Http, $sha)

# 2) detail
$detailBody = @{ paymentId = $PaymentId } | ConvertTo-Json -Compress
$detail = Invoke-Probe -Method POST -Url "$Base/v1/payment/review/detail" -Cookie $cookie -Body $detailBody
Write-Output ("POST /review/detail       -> {0}" -f $detail.Http)

$authFailed = ($detail.Http -eq 401 -or $detail.Http -eq 403)

$pending = $null
$paid = $null
if (-not $authFailed) {
  $pBody = @{
    page = 1; pageSize = 10
    filter = @{ status = "pending"; keyword = $Keyword }
  } | ConvertTo-Json -Compress -Depth 5
  $pending = Invoke-Probe -Method POST -Url "$Base/v1/payment/review/list" -Cookie $cookie -Body $pBody
  Write-Output ("POST /list status=pending -> {0}" -f $pending.Http)

  $dBody = @{
    page = 1; pageSize = 10
    filter = @{ status = "paid"; keyword = $Keyword }
  } | ConvertTo-Json -Compress -Depth 5
  $paid = Invoke-Probe -Method POST -Url "$Base/v1/payment/review/list" -Cookie $cookie -Body $dBody
  Write-Output ("POST /list status=paid    -> {0}" -f $paid.Http)
} else {
  Write-Output "401/403: stopping after detail, list endpoints not called"
}

$detailData = $null
if ($detail.Json -is [pscustomobject] -and $detail.Json.PSObject.Properties.Name -contains "data") {
  $detailData = $detail.Json.data
}

$note = ""
if ($authFailed) {
  $note = "detail returned " + $detail.Http + "; session invalid or expired (cookie header already in name=value form)"
}

$pendingRows = @(Get-Rows $pending)
$paidRows = @(Get-Rows $paid)
$pendingHttp = $null
if ($pending) { $pendingHttp = $pending.Http }
$paidHttp = $null
if ($paid) { $paidHttp = $paid.Http }

$result = [ordered]@{
  probed_at      = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  base           = $Base
  cookie_present = $true
  version        = [ordered]@{ http = $ver.Http; sha = $sha }
  detail         = [ordered]@{
    http = $detail.Http
    ok   = ((-not $authFailed) -and ($detail.Http -eq 200))
    data = $detailData
  }
  list_pending   = [ordered]@{
    http      = $pendingHttp
    called    = ($null -ne $pending)
    count     = $pendingRows.Count
    count_note = $(if ($null -eq $pending) { "not called (auth failed) -- 0 does NOT mean empty" } else { "" })
    rows      = $pendingRows
  }
  list_paid      = [ordered]@{
    http      = $paidHttp
    called    = ($null -ne $paid)
    count     = $paidRows.Count
    count_note = $(if ($null -eq $paid) { "not called (auth failed) -- 0 does NOT mean absent" } else { "" })
    rows      = $paidRows
  }
  auth_failed    = $authFailed
  notes          = $note
}

$json = $result | ConvertTo-Json -Depth 12
if ($cookie -and $json.Contains($cookie)) {
  $json = $json.Replace($cookie, "<redacted>")
  Write-Output "WARN: cookie echoed in response; stripped from output"
}
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($OutFile, $json, $utf8NoBom)
Write-Output ("written: {0}" -f $OutFile)

if ($authFailed) { exit 3 }
exit 0
