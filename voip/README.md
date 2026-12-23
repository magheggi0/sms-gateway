# voip: la SIM del modem come linea del centralino

Container accanto al gateway SMS, sullo stesso modem Quectel (EC25/EG25). Asterisk con
`chan_quectel` fa solo da **ponte**: le chiamate in arrivo sulla SIM vanno al centralino
come trunk SIP, e quelle che il centralino manda al trunk escono dalla SIM. Non ha interni né telefoni.

```
SIM ── modem Quectel ──┬── ModemManager → sms-gateway (SMS, interfaccia AT 03)
                       └── Asterisk + chan_quectel (voce: interfaccia AT 02 + audio USB)
                                   │ trunk SIP "peer" (per IP, senza registrazione)
                                   ▼
                              centralino (Yeastar)
```

- **SMS**: restano al gateway SMS. `chan_quectel` ha gli SMS spenti (`disablesms`) e, alla
  compilazione, non cambia più la memoria e le notifiche degli SMS del modem (`AT+CPMS`/`AT+CNMI`).
- **Sicurezza**: risponde solo all'IP del centralino (ACL e identificazione per IP, nessun
  endpoint anonimo). Il firewall del server deve comunque permettere SIP e RTP solo dal centralino.
- **Riavvii del modem**: porta AT e scheda audio si cercano da sole; se cambiano nome
  (modem riavviato o ricollegato) la configurazione si aggiorna e `chan_quectel` si ricarica.

## Requisiti del modem

1. **VoLTE** (in Italia il 3G è spento): con `ModemManager` in debug (`MM_DEBUG=1` nel gateway SMS)
   `mmcli -m any --command='AT+QCFG="ims"'` deve rispondere `+QCFG: "ims",1,1`.
   Se è `0,…`: `AT+QCFG="ims",1` e riavvio del modem (`AT+CFUN=1,1`).
2. **Audio USB (UAC)**, una volta sola (resta salvato):
   - `AT+QCFG="USBCFG"` → per esempio `+QCFG: "usbcfg",0x2C7C,0x0125,1,1,1,1,1,0,0`
   - rimandare **la stessa risposta con l'ultima cifra a 1**: `AT+QCFG="USBCFG",0x2C7C,0x0125,1,1,1,1,1,0,1`
     (se la risposta ha meno di 7 cifre dopo `0x0125` il firmware non ha l'audio USB);
   - riavvio del modem (`AT+CFUN=1,1`). Sul server, `cat /proc/asound/cards` deve mostrare una
     scheda del modem (di solito `Android`).
   - Firmware EG25-G 30.200: se in chiamata non si sente chi chiama (audio solo in un senso),
     `AT+QAUDMOD=3` (resta salvato); in alternativa aggiornare il firmware del modem.
3. Nel **gateway SMS**: `MM_RESERVED_IFACES=02`, così ModemManager lascia l'interfaccia 02 alla voce
   e usa la 03.

### Voce sulla porta seriale (`AUDIO_MODE=serial`, predefinita)

La voce passa sull'interfaccia 01 del modem (`AT+QPCMV=1,0`, lo manda
`chan_quectel` a ogni chiamata). Quella porta di solito trasmette il GPS (NMEA): va zittita una volta,
`AT+QGPSCFG="outport","none"` (resta salvato). Il gateway SMS la ignora già.

**Allineamento della voce** (patch `patches/serial_align.inc`): la voce sulla porta seriale è PCM a 16 bit, ma una
lettura può restituire un numero dispari di byte. Senza la patch il byte in più si perdeva e da lì in poi i campioni
erano disallineati: voce a scatti e rumorosa, toni DTMF di chi chiama non riconosciuti (il menu del centralino aspetta
la selezione), di solito dalla seconda chiamata in poi. Con la patch il byte avanzato si rimette davanti alla lettura
successiva, a ogni chiamata la porta della voce si svuota e, se il flusso risulta spostato di un byte (salti
enormi tra campioni vicini per 3 blocchi di fila), il modulo si riallinea da solo (nel debug: «voce seriale riallineata»).

**Volume in ingresso**: con il firmware 30.200 la voce del chiamante arriva quasi muta; `AT+QRXGAIN=16384`
(predefinito 8192) e `AT+CLVL=5` la portano a un livello normale.

## Compose (Dockge)

```yaml
services:
  voip-gsm:
    build: https://github.com/magheggi0/sms-gateway.git#main:voip
    image: voip-gsm:local
    pull_policy: build
    container_name: voip-gsm
    restart: unless-stopped
    network_mode: host
    privileged: true
    volumes:
      - /dev:/dev
    environment:
      YEASTAR_IP: "192.168.1.5"
      GSM_DID: "3XXXXXXXXX"     # numero della SIM: è il numero chiamato che arriva al centralino
```

La prima costruzione compila Asterisk: richiede diversi minuti.

| Variabile        | Predefinito | Significato |
|------------------|-------------|-------------|
| `YEASTAR_IP`     | —           | IP del centralino (obbligatorio): l'unico che può usare il trunk |
| `YEASTAR_PORT`   | `5060`      | Porta SIP del centralino |
| `SIP_PORT`       | `5070`      | Porta SIP di questo ponte |
| `RTP_START`/`RTP_END` | `16000`/`16100` | Porte della voce |
| `GSM_DID`        | `gsm`       | Numero chiamato inviato al centralino per le chiamate entranti (per l'instradamento in entrata) |
| `AT_IFACE`       | `02`        | Interfaccia USB AT del modem usata per la voce (deve essere in `MM_RESERVED_IFACES` del gateway SMS) |
| `AUDIO_MODE`     | `serial`    | Voce sulla porta seriale USB (`serial`, interfaccia `AUDIO_IFACE`) o sull'audio USB (`uac`). Con l'EG25-G 30.200 l'audio USB si inceppa: usare `serial` |
| `AUDIO_IFACE`    | `01`        | Interfaccia USB della voce in modalità `serial` (sul Quectel la porta NMEA/GPS) |
| `ALSADEV`        | trovata     | Scheda audio del modem in modalità `uac`, es. `plughw:CARD=EG25GC,DEV=0` |
| `JB_SIZE`        | `200`       | Buffer di compensazione dell'audio verso il modem, in ms (`0` = spento): senza, voce a singhiozzi |
| `DTMF_MIN_DURATION` | `50`    | Durata minima di un tono DTMF di chi chiama, in ms (chan_quectel di serie 80) |
| `DTMF_MIN_INTERVAL` | `60`    | Pausa minima tra due toni uguali di seguito, in ms (di serie 200: «2 2 2» perdeva dei tasti) |
| `DTMF_MIN_GAP`   | `30`        | Distanza minima tra inizio e fine di un tono, in ms (di serie 45) |
| `WATCH_INTERVAL` | `15`        | Secondi tra un controllo del modem e l'altro |

## Centralino (Yeastar serie P)

**Trunk** (Linee › Trunk › Aggiungi):
- tipo **Peer Trunk**, protocollo SIP, trasporto UDP;
- indirizzo `IP del server` (es. `192.168.1.254`), porta `5070`;
- codec **G.711 A-law** (e u-law); DTMF RFC 2833/4733;
- nessuna registrazione né credenziali (il ponte accetta solo l'IP del centralino).

**Instradamento in entrata**: DID = `GSM_DID` (o «qualsiasi» su questo trunk) → interno, gruppo o IVR.
**Instradamento in uscita**: le chiamate da far uscire dalla SIM verso questo trunk; il numero
esce così com'è (nazionale `3331234567` o internazionale `+39…`).

## Chiamate d'allarme dal gestionale (AMI)

Il gestionale della sede può far partire una chiamata dalla SIM (allarme camere: presenza continua per almeno un minuto).
Si attiva con due variabili; senza, l'AMI di Asterisk resta spenta.

```yaml
    environment:
      AMI_SECRET: "…"            # almeno 12 caratteri: lo stesso in VOIP_AMI_SECRET del .env della sede
      AMI_PERMIT: "192.168.1.X"  # IP del gestionale della sede: l'unico che può collegarsi
```

| Variabile    | Predefinito | Significato |
|--------------|-------------|-------------|
| `AMI_SECRET` | (vuoto)     | Segreto dell'utente AMI (vuoto = AMI spenta) |
| `AMI_PERMIT` | —           | IP ammesso (obbligatorio con `AMI_SECRET`) |
| `AMI_PORT`   | `5038`      | Porta dell'AMI |
| `AMI_USER`   | `allarme`   | Utente AMI: può solo far partire chiamate (`write = originate`) |

La chiamata esce da `Quectel/gsm0` e alla risposta va nel contesto `allarme`: il messaggio
`/var/lib/asterisk/sounds/custom/allarme.wav` (8 kHz, mono, 16 bit, con un volume) due volte, oppure, senza file,
toni d'allarme per 20 secondi. Il firewall del server deve lasciare la porta dell'AMI solo all'IP del gestionale.
Prova: `docker exec voip-gsm asterisk -rx 'channel originate Quectel/gsm0/3XXXXXXXXX extension s@allarme'`.

## Controlli

```sh
docker logs voip-gsm 2>&1 | grep '\[voip\]'
docker exec voip-gsm asterisk -rx 'quectel show devices'     # gsm0: Free = pronto
docker exec voip-gsm asterisk -rx 'pjsip show endpoint yeastar'
```
