"""Transport existing ledger alerts; never decide production or spend permission."""
import json, os, sqlite3, subprocess, time
from urllib.parse import urlsplit


def notification_configuration():
    url=os.environ.get('FACTORY_ALERT_WEBHOOK_URL','')
    channel=os.environ.get('FACTORY_ALERT_CHANNEL') or ('webhook' if url else 'desktop' if os.name=='nt' else 'unconfigured')
    parts=urlsplit(url)
    error='delivery_unconfigured' if channel not in {'webhook','desktop'} else ''
    if channel=='webhook' and (parts.scheme!='https' or not parts.hostname or parts.username or parts.password):
        error='delivery_configuration_invalid'
    if channel=='desktop' and os.name!='nt':error='desktop_session_unavailable'
    return channel,url,error


def _desktop(payload):
    # Fixed script; only a small JSON payload crosses stdin, never shell interpolation.
    script=r'''$ErrorActionPreference='Stop'
$n=($input | Out-String | ConvertFrom-Json)
[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] > $null
$xml=New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastText02"><text id="1"></text><text id="2"></text></binding></visual></toast>')
$t=$xml.GetElementsByTagName('text')
$t.Item(0).AppendChild($xml.CreateTextNode('Listing Factory: order needs a decision')) > $null
$t.Item(1).AppendChild($xml.CreateTextNode($n.order_id.Substring(0,[Math]::Min(12,$n.order_id.Length))+' / '+$n.reason_code+'. Open the local console.')) > $null
$toast=[Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag=$n.event_id.Substring(0,[Math]::Min(16,$n.event_id.Length))
$toast.Group='ListingFactory'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.PowerShell').Show($toast)
'''
    if os.name!='nt':raise OSError('Desktop notification requires an interactive Windows session')
    subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],input=json.dumps(payload, ensure_ascii=True).encode('ascii'),
                   stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=10,check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def deliver_once(ledger, *, send=None):
    channel,url,error=notification_configuration()
    if error:return {'status':error}
    from .batch_ledger import identity
    from .batch_console import recover_authorized_order
    granted=set((ledger.settings()['policy'].get('recovery_authorization') or {}).get('jobs',[]))
    recovering=[]
    for order in ledger.rows(active_only=True):
        if order['id'] not in granted or order['state']!='exception':continue
        try:
            if recover_authorized_order(ledger,order,preview=True):recovering.append(order['id'])
        except (OSError,ValueError,KeyError,TypeError,AttributeError):
            pass  # Unreadable evidence is a real exception, never a silent pass.
    row=ledger.claim_notice(channel_revision=identity({'channel':channel,'endpoint':url}),recovering_jobs=recovering)
    if not row:return {'status':'idle'}
    payload={'event_id':row['id'],'order_id':row['job'],'reason_code':row['code'],
             'action':'Open the authenticated local production console to inspect evidence and decide.',
             'acknowledgement_is_not_approval':True}
    try:
        if send is not None:send(url,payload)
        elif channel=='desktop':_desktop(payload)
        else:
            import httpx
            with httpx.Client(timeout=5,follow_redirects=False,trust_env=False) as client:
                response=client.post(url,json=payload,headers={'Idempotency-Key':row['id']})
                response.raise_for_status()
    except Exception:
        ledger.settle_notice(row,delivered=False)
        return {'status':'delivery_retry','event_id':row['id']}
    ledger.settle_notice(row,delivered=True)
    return {'status':'delivered','event_id':row['id']}


def run_notifications(ledger,stop):
    while not stop.is_set():
        try:deliver_once(ledger)
        except (OSError,ValueError,RuntimeError,sqlite3.Error):
            # The loop stays alive during bounded maintenance. A healthy transport is
            # established only by delivered records, never by this thread's presence.
            pass
        stop.wait(5)
    # Settlement may enqueue the last exception immediately before a drain exits.
    # Flush the same durable outbox; failed notices remain pending for the next run.
    deadline=time.monotonic()+12
    for _ in range(50):
        if time.monotonic()>=deadline:break
        try:
            if deliver_once(ledger)['status']!='delivered':break
        except (OSError,ValueError,RuntimeError,sqlite3.Error):break
