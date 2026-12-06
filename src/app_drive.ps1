param(
  [ValidateSet('send', 'stop', 'new', 'probe', 'config')] [string]$Action = 'probe',
  [string]$TitleB64 = '',
  [string]$TextB64 = '',
  [string]$CwdB64 = '',
  [string]$Model = '',    # sidebar label, e.g. 'Opus 5.5' (empty = leave as is)
  [string]$Effort = '',   # Low | Medium | High | Extra | Max
  [string]$Perm = '',     # Auto | Manual | Accept edits | Plan | Bypass permissions
  [string]$Ultracode = '',     # on | off | '' (leave as is)
  [string]$NewInKind = '',     # new only: folder | group | '' (generic New button)
  [string]$NewInNameB64 = '',  # new only: folder leaf (folder) or sidebar group name (group), base64 utf8
  [switch]$ConfirmBypass  # the person confirmed "Bypass all permissions?" on the web page
)
# Drive the Claude desktop App through UI Automation (the App has no local API). Used by
# claude_remote.py so turns typed on the phone land in the App's own live sessions.
#   send  : select sidebar session <Title>, type <Text>, press Send
#   stop  : select sidebar session <Title>, press Stop
#   new   : press New (or the per-group "New session in ..." button when -NewInKind/-NewInNameB64
#           are given), pick folder <Cwd> (from the folder menu's Recent list) unless the App already
#           preset it, type <Text>, Send
#   probe : is the accessibility tree there at all?
#   config: apply -Model/-Effort/-Ultracode/-Perm to whatever session is open
# send/new also take -Model/-Effort/-Ultracode/-Perm: picked in the composer's own menus before
# typing, exactly as a click would (the App stores them per session). A pick that doesn't take FAILs
# before Send.
# Works only while this desktop is rendered (RDP connected, or detached to the console by
# rdp-detach.cmd / the autodetach task). Otherwise Chromium exposes no tree and we FAIL.
# Prints exactly one line: OK <detail> | FAIL <reason>. Every FAIL happens before Send is pressed,
# so FAIL always means nothing was sent.
# Source must stay ASCII-only (PS 5.1): non-ASCII text is built from char codes below.
$ErrorActionPreference = 'Stop'
function Out1($s) { [Console]::Out.WriteLine($s); exit 0 }
function Dec($b) { if ($b) { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b)) } else { '' } }
$DOT = [string][char]0x00B7                      # the middle dot in "Opus 5.5 Medium . Ultracode"
$SEND_ZH = [string][char]0x53D1 + [char]0x9001   # Chinese UI label of the Send button
try {
  $Ultracode = "$Ultracode".Trim().ToLower()
  if ($Ultracode -notin @('', 'on', 'off')) { Out1 "FAIL bad-ultracode($Ultracode)" }
  $NewInKind = "$NewInKind".Trim().ToLower()
  if ($NewInKind -notin @('', 'folder', 'group')) { Out1 "FAIL bad-new-in-kind($NewInKind)" }
  Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
  $A = [Windows.Automation.AutomationElement]
  $p = Get-Process claude -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if (-not $p) { Out1 'FAIL no-app-window' }
  $win = $A::RootElement.FindFirst('Children', (New-Object Windows.Automation.PropertyCondition($A::ProcessIdProperty, $p.Id)))
  if (-not $win) { Out1 'FAIL no-uia-window' }
  function All { $win.FindAll('Descendants', [Windows.Automation.Condition]::TrueCondition) }
  # Chromium builds its accessibility tree lazily: the first query often returns almost nothing.
  $els = $null
  for ($i = 0; $i -lt 4; $i++) { $els = All; if ($els.Count -ge 50) { break }; Start-Sleep -Milliseconds 800 }
  if ($els.Count -lt 50) { Out1 "FAIL uia-tree-empty($($els.Count)) desktop-not-rendered" }
  function OfType($t) { All | Where-Object { $_.Current.ControlType.ProgrammaticName -eq "ControlType.$t" } }
  function Btn($rx) { OfType Button | Where-Object { $_.Current.Name -match $rx } | Select-Object -First 1 }
  function Inv($el) { $el.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke() }
  if ($Action -eq 'probe') { Out1 "OK tree=$($els.Count)" }

  $STOP_RX = '^Stop( response| generating)?$'
  function Ec($el) { $el.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern) }
  function Radio($menu, $rx) {
    $menu.FindAll('Descendants', (New-Object Windows.Automation.PropertyCondition($A::ControlTypeProperty, [Windows.Automation.ControlType]::RadioButton))) |
      Where-Object { $_.Current.Name -match $rx } | Select-Object -First 1
  }
  function CloseModelMenu {
    $mb = Btn '^Model: '
    if ($mb) { try { (Ec $mb).Collapse() } catch {} }
  }
  function HasUltracode($name) { $name -match (' ' + [regex]::Escape($DOT) + ' Ultracode') }
  # Open Model menu (if closed) and its Effort submenu (if closed); returns the submenu or FAILs.
  function OpenEffortSub {
    $mb = Btn '^Model: '
    if (-not $mb) { Out1 'FAIL config-no-model-button' }
    if ((Ec $mb).Current.ExpandCollapseState -ne 'Expanded') { (Ec $mb).Expand(); Start-Sleep -Milliseconds 900 }
    $sub = OfType Menu | Where-Object { $_.Current.Name -match '^Effort' } | Select-Object -First 1
    if (-not $sub) {
      $em = OfType MenuItem | Where-Object { $_.Current.Name -match '^Effort' } | Select-Object -First 1
      if (-not $em) { CloseModelMenu; Out1 'FAIL config-no-effort' }
      (Ec $em).Expand(); Start-Sleep -Milliseconds 800
      $sub = OfType Menu | Where-Object { $_.Current.Name -match '^Effort' } | Select-Object -First 1
    }
    if (-not $sub) { CloseModelMenu; Out1 'FAIL config-no-effort-menu' }
    return $sub
  }
  function ApplyConfig {
    if ($Model -or $Effort -or $Ultracode) {
      $mb = Btn '^Model: '
      if (-not $mb) { Out1 'FAIL config-no-model-button' }
      if ($Model) {
        $ec = Ec $mb; $ec.Expand(); Start-Sleep -Milliseconds 900
        $menu = OfType Menu | Where-Object { $_.Current.Name -match '^Model: ' } | Select-Object -First 1
        if (-not $menu) { try { $ec.Collapse() } catch {}; Out1 'FAIL config-no-model-menu' }
        $r = Radio $menu ('^' + [regex]::Escape($Model) + '( |$)')
        if (-not $r) { try { $ec.Collapse() } catch {}; Out1 "FAIL config-model-not-offered($Model)" }
        Inv $r; Start-Sleep -Milliseconds 900
        # switching mid-session asks "Switch model?" (the cache is per model, next turn re-reads the
        # whole session). Choosing a model on the web page is that confirmation; never tick "Don't ask again".
        $sw = Btn '^Switch model$'
        if ($sw) { Inv $sw; Start-Sleep -Milliseconds 900 }
      }
      if ($Ultracode) {
        $want = ($Ultracode -eq 'on')
        $mb = Btn '^Model: '
        $cur = if ($mb) { HasUltracode $mb.Current.Name } else { $null }
        if ($cur -ne $want) {
          $sub = OpenEffortSub
          $cb = $sub.FindAll('Descendants', (New-Object Windows.Automation.PropertyCondition($A::ControlTypeProperty, [Windows.Automation.ControlType]::CheckBox))) |
            Where-Object { $_.Current.Name -match '^Ultracode' } | Select-Object -First 1
          if (-not $cb) { $cb = OfType CheckBox | Where-Object { $_.Current.Name -match '^Ultracode' } | Select-Object -First 1 }
          if (-not $cb) { CloseModelMenu; Out1 'FAIL config-ultracode-missing' }
          $tp = $cb.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern)
          $isOn = ("$($tp.Current.ToggleState)" -eq 'On')
          if ($isOn -ne $want) { $tp.Toggle(); Start-Sleep -Milliseconds 700 }
        }
      }
      if ($Effort) {
        $sub = OpenEffortSub
        $r = Radio $sub ('^' + [regex]::Escape($Effort) + '( |$)')
        if (-not $r) { CloseModelMenu; Out1 "FAIL config-effort-not-offered($Effort)" }
        Inv $r; Start-Sleep -Milliseconds 700
      }
      CloseModelMenu
      Start-Sleep -Milliseconds 400
      $mb = Btn '^Model: '
      $nm = if ($mb) { $mb.Current.Name } else { '' }
      if ($Model -and $nm -notmatch [regex]::Escape($Model)) { Out1 "FAIL config-model-not-applied($nm)" }
      if ($Effort -and $nm -notmatch [regex]::Escape($Effort)) { Out1 "FAIL config-effort-not-applied($nm)" }
      if ($Ultracode -and ((HasUltracode $nm) -ne ($Ultracode -eq 'on'))) { Out1 "FAIL config-ultracode-not-applied($nm)" }
    }
    if ($Perm) {
      $modes = '^(Permissions: )?(Auto|Manual|Accept edits|Plan|Bypass permissions)( |$)'   # new-chat page prefixes 'Permissions: '
      $pb = OfType Button | Where-Object { $_.Current.Name -match $modes -and $_.GetSupportedPatterns().ProgrammaticName -match 'ExpandCollapse' } | Select-Object -First 1
      if (-not $pb) { Out1 'FAIL config-no-permission-button' }
      if ($pb.Current.Name -notmatch ('^(Permissions: )?' + [regex]::Escape($Perm) + '( |$)')) {
        $ec = Ec $pb; $ec.Expand(); Start-Sleep -Milliseconds 900
        $menu = OfType Menu | Where-Object { $_.Current.Name -eq $pb.Current.Name } | Select-Object -First 1
        if (-not $menu) { $menu = OfType Menu | Select-Object -First 1 }
        $r = if ($menu) { Radio $menu ('^' + [regex]::Escape($Perm) + '( |$)') }
        if (-not $r) { try { $ec.Collapse() } catch {}; Out1 "FAIL config-permission-not-offered($Perm)" }
        Inv $r; Start-Sleep -Milliseconds 900
        # switching to Bypass asks "Bypass all permissions?". Only a human may say yes: the web page
        # shows the same question and passes -ConfirmBypass; otherwise cancel and report.
        $dlg = OfType Window | Where-Object { $_.Current.Name -match '^Bypass all permissions' } | Select-Object -First 1
        if ($dlg) {
          $bt = $dlg.FindAll('Descendants', (New-Object Windows.Automation.PropertyCondition($A::ControlTypeProperty, [Windows.Automation.ControlType]::Button)))
          $yes = $bt | Where-Object { $_.Current.Name -eq 'Bypass permissions' } | Select-Object -First 1
          $no = $bt | Where-Object { $_.Current.Name -eq 'Cancel' } | Select-Object -First 1
          if (-not $ConfirmBypass -or -not $yes) { if ($no) { Inv $no }; Out1 'FAIL config-bypass-needs-confirm' }
          Inv $yes; Start-Sleep -Milliseconds 900
        }
        $pb = OfType Button | Where-Object { $_.Current.Name -match $modes } | Select-Object -First 1
        if (-not $pb -or $pb.Current.Name -notmatch ('^(Permissions: )?' + [regex]::Escape($Perm))) { Out1 "FAIL config-permission-not-applied($($pb.Current.Name))" }
      }
    }
  }
  if ($Action -eq 'config') { ApplyConfig; Out1 'OK config' }   # applies to whatever session is open

  function TypeAndSend($text) {
    if (-not $text) { Out1 'FAIL empty' }
    $edit = OfType Edit | Where-Object { $_.Current.Name -eq 'Prompt' } | Select-Object -First 1
    if (-not $edit) { Out1 'FAIL no-composer' }
    $vp = $edit.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
    $vp.SetValue($text); Start-Sleep -Milliseconds 600
    $send = Btn ('^(Send|Send message|' + $SEND_ZH + ')$')
    if (-not $send -or -not $send.Current.IsEnabled) { try { $vp.SetValue('') } catch {}; Out1 'FAIL no-send-button' }
    Inv $send
  }

  if ($Action -eq 'new') {
    $cwd = (Dec $CwdB64).TrimEnd('\')
    $n = $null; $via = 'new'
    $inName = Dec $NewInNameB64
    if ($NewInKind -and $inName) {
      # per-group buttons in the sidebar tree:
      #   folder group: "New session in <leaf> . <parent dir>"
      #   manual group: "New session in <folder leaf>, added to <GroupName>"
      $rxIn = '^New session in .*, added to ' + [regex]::Escape($inName) + '$'
      if ($NewInKind -eq 'folder') { $rxIn = '^New session in ' + [regex]::Escape($inName) + ' ' + [regex]::Escape($DOT) }
      $cands = @(OfType Button | Where-Object { $_.Current.Name -match $rxIn })
      if ($cands.Count -gt 1 -and $NewInKind -eq 'folder' -and $cwd) {
        $par = Split-Path $cwd -Parent
        $best = $cands | Where-Object { $_.Current.Name.TrimEnd('\').EndsWith(' ' + $DOT + ' ' + $par.TrimEnd('\')) } | Select-Object -First 1
        if ($best) { $n = $best }
      }
      if (-not $n -and $cands.Count -gt 0) { $n = $cands[0] }
      if ($n) { $via = "new-in-$NewInKind" }
    }
    if (-not $n) { $n = Btn '^New$' }
    if (-not $n) { Out1 'FAIL no-new-button' }
    Inv $n; Start-Sleep -Milliseconds 1800
    if ($cwd) {
      # the per-group button presets the folder; pick from Recent only if it disagrees with -CwdB64
      $f = Btn '^Folder: '
      if (-not $f) { Out1 'FAIL no-folder-button' }
      if ($f.Current.Name.Substring(8).TrimEnd('\') -ne $cwd) {
        $ec = $f.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern)
        $ec.Expand(); Start-Sleep -Milliseconds 1200
        $menu = OfType Menu | Select-Object -First 1
        $pick = $null
        if ($menu) {
          $search = $menu.FindFirst('Descendants', (New-Object Windows.Automation.PropertyCondition($A::ControlTypeProperty, [Windows.Automation.ControlType]::Edit)))
          if ($search) { $search.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern).SetValue((Split-Path $cwd -Leaf)); Start-Sleep -Milliseconds 900 }
          # each Recent entry is a RadioButton named by the folder's leaf, full path in HelpText
          $pick = $menu.FindAll('Descendants', (New-Object Windows.Automation.PropertyCondition($A::ControlTypeProperty, [Windows.Automation.ControlType]::RadioButton))) |
            Where-Object { $_.Current.HelpText.TrimEnd('\') -eq $cwd } | Select-Object -First 1
        }
        if (-not $pick) { try { $ec.Collapse() } catch {}; Out1 'FAIL folder-not-in-app-recent' }
        Inv $pick; Start-Sleep -Milliseconds 900
        $f = Btn '^Folder: '
        if (-not $f -or $f.Current.Name.Substring(8).TrimEnd('\') -ne $cwd) { Out1 'FAIL folder-not-applied' }
      }
    }
    ApplyConfig
    TypeAndSend (Dec $TextB64)
    Out1 "OK sent-new via=$via"
  }

  $title = Dec $TitleB64
  if (-not $title) { Out1 'FAIL no-title' }
  $rx = '^' + [regex]::Escape($title) + '( |$)'
  # sidebar rows were Buttons; since the App update of 2026-11-25 they are Hyperlinks named
  # "<title>[ Running][ Started by Claude from <parent>]"
  function Row { All | Where-Object { $_.Current.ControlType.ProgrammaticName -match '^ControlType\.(Hyperlink|Button)$' -and $_.Current.Name -match $rx -and $_.Current.Name -notmatch '^(More options for|Hide nested|Show \d+)' } | Select-Object -First 1 }
  $t = Row
  for ($k = 0; -not $t -and $k -lt 3; $k++) {
    # nested (child) sessions are collapsed under their parent; long lists need "Show N more" / "Load more"
    $more = @(OfType Button | Where-Object { $_.Current.Name -match '^Show \d+ nested sessions|^Show \d+ more in |^Load more sessions' })
    if (-not $more) { break }
    $more | ForEach-Object { try { Inv $_ } catch {} }
    Start-Sleep -Milliseconds 1200
    $t = Row
  }
  if (-not $t) { Out1 'FAIL not-in-sidebar' }
  $wasRunning = ($t.Current.Name -match ' Running( |$)')
  Inv $t; Start-Sleep -Milliseconds 1500

  if ($Action -eq 'stop') {
    # the composer's Send button turns into Stop while a turn runs; give it up to 3 s to show
    $s = $null
    for ($i = 0; $i -lt 6; $i++) { $s = Btn $STOP_RX; if ($s) { break }; Start-Sleep -Milliseconds 500 }
    if ($s) { Inv $s; Out1 'OK stopped' }
    if ($wasRunning) { Out1 'FAIL no-stop-button' } else { Out1 'FAIL no-stop-button(not-running)' }
  }
  # a turn may be running: with text in the composer Stop becomes Send and the App queues the message
  ApplyConfig
  TypeAndSend (Dec $TextB64)
  Out1 'OK sent'
} catch {
  Out1 ('FAIL exception ' + ($_.Exception.Message -replace '\s+', ' '))
}
