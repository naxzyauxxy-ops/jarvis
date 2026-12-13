# Real phone calls

J.A.R.V.I.S. can ring your actual phone number when something happens. You can also call it from your cell like
any other number. Speech recognition (faster-whisper) and Jarvis's voice (Kokoro/Piper) run on your PC, so there
are no ElevenLabs, OpenAI Realtime or other per-minute AI voice fees. The speech models load when a call starts
and are unloaded 60 s after it ends.

![Live phone call in the HUD](images/telephony-call.png)

## Choose a carrier

All carriers sit behind one interface (`CallTransport` in `src/jarvis/comms/transports.py`). Switch between them in
**Settings → Phone line** without changing anything else.

| Carrier | What you need | Ongoing cost | Status |
|---|---|---|---|
| **SIP trunk** (`sip`) | An account with any SIP provider that supports registration: Telnyx, VoIP.ms, Zadarma, Twilio SIP Domains, Asterisk/FreePBX… | Per-minute usage (typically about 0.5–2¢/min), plus the provider's rental fee for a phone number if you want people to call in (often about $1/month) | Built in. Tested against Asterisk over UDP, TCP and TLS |
| **Spare Android phone** (`bluetooth_hfp`) | An old Android phone with a SIM, paired to the PC over Bluetooth, with USB debugging on, plus Android platform-tools | Whatever that SIM's plan costs | Experimental. Depends on your phone and Bluetooth driver |
| **USB GSM modem** (`gsm_modem`) | A 3G/4G USB modem with voice support (Huawei E1550/E173 class, SIMCom SIM7600, Quectel EC25) plus a SIM | Whatever that SIM's plan costs | Experimental. AT commands are standard; audio set-up varies by vendor |

No software can avoid the carrier's charges. The SIP trunk path removes the *subscription*, not the per-minute
cost or the number rental. If you only need Jarvis to call *you*, many trunks let you skip renting a number
(check your provider's caller-ID rules).

The **Tailscale app path** (J.A.R.V.I.S. Comms PWA plus a free ntfy push) stays available alongside any carrier,
costs nothing, and is the fallback when the phone line is down (`telephony.route = phone`).

## Set up a SIP trunk

1. Create a **SIP credential / registration** login with your provider and note the server, username and
   password. Point your phone number (if you rent one) at that login.
2. In **Settings → Phone line**: enable the line, choose **SIP trunk**, enter your cell number in international
   format (for example `+15551234567`), choose an access code, and fill in the server, username and password.
3. Click **Save & connect**. The HUD's TELEPHONY panel should show **REGISTERED**.
4. Click **Call my cell now (test)**. Your phone rings and Jarvis briefs you; talk back, or say "goodbye".
5. Call your Jarvis number from your cell, type the access code and `#`, and talk.

Provider notes. These are starting points; follow your provider's current documentation.

| Provider | Server | Dial format | Notes |
|---|---|---|---|
| Telnyx | `sip.telnyx.com` | E.164 (`+1555…`) | Use a SIP connection with *credentials* authentication and an outbound voice profile |
| VoIP.ms | Your chosen POP, for example `newyork1.voip.ms` | Digits (`1555…` in North America) | Create a sub-account, route the number to it, and register to the same POP |
| Zadarma | `sip.zadarma.com` | E.164 or digits | Use your SIP number and password from the personal area |
| Twilio | `<name>.sip.twilio.com` (SIP Domain) | E.164 | Elastic SIP Trunking doesn't register clients. Use a SIP Domain with registration and a credential list, and route your number to it with `<Dial><Sip>` (a TwiML Bin works) |
| Asterisk / FreePBX | Your PBX | Your dial plan | Create a PJSIP endpoint with `rtp_symmetric`, `force_rport` and `rewrite_contact` |

Advanced fields live in `%APPDATA%\JARVIS\config.json` under `telephony.sip`: `port`, `auth_username`,
`domain`, `from_user`, `codecs` (`pcmu`, `pcma`), `rtp_port_min`/`rtp_port_max`, `keepalive_s`,
`trusted_ips`, `public_ip`, `tls_verify`.

### NAT and firewalls

You don't need to forward any ports on your router. Jarvis registers outbound, learns its public address from the
trunk (`rport`/`received`), keeps the NAT mapping open with CRLF keep-alives every 25 s, and sends media first so
the provider latches onto it (symmetric RTP). If inbound calls never arrive:

- switch to **TCP** or **TLS** (one long-lived connection carries inbound calls), or
- set `telephony.sip.public_ip` if you have a static public IP, or
- allow JARVIS through Windows Firewall when it prompts (private networks).

## Spare Android phone over Bluetooth

1. Pair the phone with the PC and allow *phone audio / calls*. Windows then shows the phone's call audio as
   sound devices, usually with "Hands-Free" in the name.
2. On the phone, enable **Developer options → USB debugging**. Install Android platform-tools on the PC and
   accept the debugging prompt (`adb devices` should list the phone). Wi-Fi debugging also works.
3. In Settings, choose **Spare Android phone**. Use **List audio devices** to find the input and output names.

Jarvis dials with Android's CALL intent and answers or hangs up with headset key events. It reads call state and
caller ID from a small loop running *on the phone*, so the PC does no polling. Android versions and phone makers
differ; on some phones the caller ID is hidden from `dumpsys`. In that case add `"*"` to "Who may call me" and rely
on the access code.

## USB GSM modem

Set the control port (for example `COM5`), then choose how call audio is carried:

- **USB sound interface**: SIMCom SIM7600, Quectel EC25. Put the vendor's audio command in `telephony.gsm.audio_on`
  (for example `AT+CPCMREG=1`, or `AT+QPCMV=1,2`).
- **Serial voice port**: Huawei. Set `voice_port` (for example `COM6`) and `audio_on: ["AT^DDSETEX=2"]`.

Jarvis uses standard 3GPP 27.007 commands: `ATD`, `ATA`, `AT+CHUP`, `+CLIP` caller ID, and `+CLCC` while a call
is being connected.

## Security defaults

- **Dialling.** Jarvis only ever dials `telephony.my_number`. Neither Claude nor a paired device can make it dial
  anything else, so a hijacked conversation can't run up toll charges.
- **Inbound allow-list.** Only numbers in **Who may call me** (default: your cell) are answered. Other callers are
  rejected before the line is picked up, which costs nothing.
- **Access code.** Caller ID can be spoofed on the phone network, so inbound calls must type the access code before
  Jarvis acts. You get three tries, it is compared in constant time, and failures are audited. Without an access
  code, phone calls are limited to **read-only** tools.
- **Approvals.** Phone sessions are capped at `telephony.max_tier` (standard) and can never approve elevated
  actions unless you set `telephony.can_approve_elevated`.
- **Kill switch.** The kill switch and **Pause remote** reject inbound calls and hang up any active call.
- **Scanners.** On SIP, requests from anything other than your trunk's addresses (or addressed to Jarvis's random
  128-bit contact ID) are silently ignored, so internet SIP scanners get no response.
- **Cost caps.** Calls end after `telephony.max_call_minutes` (default 30). The usual call policy still applies:
  cooldown, hourly cap, quiet hours and DND.
- **Encryption limits.** Signalling can use TLS. Call audio uses plain RTP (SRTP isn't implemented), just like the
  phone network itself, which isn't end-to-end encrypted.
- **Stored secrets.** Your SIP password and access code are stored encrypted with Windows DPAPI and masked in the
  HUD and API.

## Troubleshooting

| Symptom | Check |
|---|---|
| `LINE FAULT: registration rejected: 401/403` | Username/password, or try `auth_username` and `domain` |
| Registered, but outbound calls fail with 403/404/484 | Dial format (`{e164}` vs `{digits}`), caller ID (`from_user`), and the provider's outbound profile |
| Calls connect but there's no audio one way | `public_ip`, firewall prompt, or switch to TCP. Make sure the provider has symmetric RTP / NAT handling enabled |
| Jarvis interrupts itself on speakerphone | Raise `telephony.barge_in_boost` (default 2.5) |
| You hear the access code prompt late on the first call | The voice phrases are cached after the first call, so later prompts play instantly |
