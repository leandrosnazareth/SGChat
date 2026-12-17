<#
.SYNOPSIS
  Restringe a porta do Ollama (padrão 11434) ao IP do servidor principal do SGChat.

.DESCRIPTION
  O Ollama não tem autenticação: quem alcançar a porta pode usar o modelo. Este script cria,
  no Firewall do Windows, duas regras de entrada:
    1. "SGChat Ollama - permitir servidor": libera a porta SOMENTE para o IP do servidor;
    2. "SGChat Ollama - bloquear demais":   bloqueia a porta para TODOS os outros endereços
                                            (IPv4: faixas complementares; IPv6: todo).
  A regra de bloqueio é necessária porque o Docker Desktop cria regras de permissão por
  programa (com.docker.backend.exe) para qualquer origem, e uma regra de permissão por porta
  sozinha não as impede. Regras de bloqueio têm precedência sobre as de permissão.

  Execute em um PowerShell COMO ADMINISTRADOR.

.PARAMETER ServerIp
  IP do servidor principal (o mesmo que aparece como origem para esta máquina).

.PARAMETER Port
  Porta publicada do Ollama (padrão 11434; OLLAMA_PORT em local-ai-host\.env).

.PARAMETER Action
  Add (padrão): cria/atualiza as regras. Remove: remove. Show: lista.

.EXAMPLE
  .\firewall.ps1 -ServerIp 192.168.1.20
  .\firewall.ps1 -Action Show
  .\firewall.ps1 -Action Remove

.NOTES
  Depois de aplicar, VERIFIQUE de outra máquina da rede (não o servidor): a conexão à porta
  deve falhar; do servidor, deve funcionar (ver local-ai-host\README.md).
#>
[CmdletBinding()]
param(
    [string]$ServerIp,
    [int]$Port = 11434,
    [ValidateSet('Add', 'Remove', 'Show')]
    [string]$Action = 'Add'
)

$ErrorActionPreference = 'Stop'
$AllowName = 'SGChat Ollama - permitir servidor'
$BlockName = 'SGChat Ollama - bloquear demais'

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function ConvertTo-UInt([string]$Ip) {
    $b = ([System.Net.IPAddress]::Parse($Ip)).GetAddressBytes()
    return ([uint64]$b[0] -shl 24) + ([uint64]$b[1] -shl 16) + ([uint64]$b[2] -shl 8) + [uint64]$b[3]
}

function ConvertTo-Ip([uint64]$Value) {
    return '{0}.{1}.{2}.{3}' -f (($Value -shr 24) -band 255), (($Value -shr 16) -band 255), (($Value -shr 8) -band 255), ($Value -band 255)
}

# Todas as faixas IPv4 exceto o IP informado (usadas na regra de bloqueio).
function Get-ComplementRanges([string]$Ip) {
    $n = ConvertTo-UInt $Ip
    $ranges = @()
    if ($n -gt 0) { $ranges += ('0.0.0.0-' + (ConvertTo-Ip ($n - 1))) }
    if ($n -lt 4294967295) { $ranges += ((ConvertTo-Ip ($n + 1)) + '-255.255.255.255') }
    return $ranges
}

if (-not (Test-Admin)) { throw 'Execute este script em um PowerShell como Administrador.' }

switch ($Action) {
    'Show' {
        Get-NetFirewallRule -DisplayName 'SGChat Ollama*' -ErrorAction SilentlyContinue |
            ForEach-Object {
                $addr = $_ | Get-NetFirewallAddressFilter
                $port = $_ | Get-NetFirewallPortFilter
                '{0,-36} {1,-6} {2,-8} porta {3}  remoto: {4}' -f $_.DisplayName, $_.Action, $_.Enabled, $port.LocalPort, ($addr.RemoteAddress -join ', ')
            }
        if (-not (Get-NetFirewallRule -DisplayName 'SGChat Ollama*' -ErrorAction SilentlyContinue)) { 'Nenhuma regra SGChat Ollama encontrada.' }
    }
    'Remove' {
        Get-NetFirewallRule -DisplayName 'SGChat Ollama*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
        'Regras removidas. ATENÇÃO: a porta volta a depender só das regras do Docker Desktop (aberta para a rede).'
    }
    'Add' {
        if (-not $ServerIp) { throw 'Informe -ServerIp <IP do servidor principal>.' }
        [void][System.Net.IPAddress]::Parse($ServerIp)
        Get-NetFirewallRule -DisplayName 'SGChat Ollama*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule

        New-NetFirewallRule -DisplayName $AllowName -Direction Inbound -Protocol TCP -LocalPort $Port `
            -RemoteAddress $ServerIp -Action Allow -Profile Any | Out-Null
        New-NetFirewallRule -DisplayName $BlockName -Direction Inbound -Protocol TCP -LocalPort $Port `
            -RemoteAddress ((Get-ComplementRanges $ServerIp) + '::/0') -Action Block -Profile Any | Out-Null

        "Regras criadas: porta $Port liberada só para $ServerIp."
        'Verifique de OUTRA máquina da rede (deve falhar):  curl.exe -m 5 http://<IP desta máquina>:' + $Port + '/api/tags'
        'E do servidor principal (deve responder):          curl -m 5 http://<IP desta máquina>:' + $Port + '/api/tags'
    }
}
