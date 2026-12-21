from datetime import timedelta
from flask import Flask, request, jsonify, render_template, session, redirect, url_for, g
from werkzeug.middleware.proxy_fix import ProxyFix
import argparse
import subprocess
import re
import sys
import time
import os
import threading

import auth
from storage import DB_PATH, init_db, log_sent, save_received, count_sent_last_hour, db, received_for, ack_received, prune

app = Flask(__name__)
app.config.update(
    SECRET_KEY=auth.load_secret_key(os.path.dirname(DB_PATH)),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=64 * 1024,
)

# Dietro un reverse proxy: numero di proxy fidati da cui leggere X-Forwarded-For
TRUST_PROXY_HOPS = int(os.environ.get("TRUST_PROXY_HOPS", "0"))
if TRUST_PROXY_HOPS > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY_HOPS, x_proto=TRUST_PROXY_HOPS)

MAX_TEXT_LENGTH = int(os.environ.get("MAX_TEXT_LENGTH", "640"))
NUMBER_RE = re.compile(r"^\+?[0-9]{6,15}$")

# Il modem invia un SMS alla volta
send_lock = threading.Lock()


def get_control_device():
    for i in range(4):
        path = f"/dev/cdc-wdm{i}"
        if os.path.exists(path):
            return path
    return "/dev/cdc-wdm0"


def run(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        class R:
            stdout = ""
            stderr = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        return R()


def get_modem_index():
    out = run(["mmcli", "-L"]).stdout
    m = re.search(r"/Modem/(\d+)", out)
    return m.group(1) if m else None


def parse_mmcli_table(text):
    fields = {}
    for raw_line in text.splitlines():
        line = raw_line
        if "|" in line:
            line = line.split("|", 1)[1]
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key and value:
            fields.setdefault(key, value)
    return fields


def enable_modem(modem, attempts=3, wait_between=3):
    for i in range(attempts):
        res = run(["mmcli", "-m", modem, "--enable"], timeout=25)
        if "successfully enabled" in (res.stdout or "").lower():
            return True
        time.sleep(wait_between)
    return False


def parse_sms_detail(text):
    fields = {}
    for raw_line in text.splitlines():
        line = raw_line
        if "|" in line:
            line = line.split("|", 1)[1]
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields.setdefault(key.strip().lower(), value.strip())
    return fields


def list_modem_sms(modem):
    listing = run(["mmcli", "-m", modem, "--messaging-list-sms"], timeout=20).stdout
    return [m.group(1) for m in re.finditer(r"(/org/freedesktop/ModemManager1/SMS/\d+)", listing)]


def purge_modem_storage(modem, keep_id=None, budget=None):
    """Svuota la memoria del modem (ModemManager la riempie con gli SMS ricevuti e
    con quelli rimasti da invii interrotti: piena, nessun SMS parte piu',
    «MemoryFull»). Gli SMS ricevuti si salvano nel database prima di cancellarli;
    keep_id: l'SMS in uscita da non toccare. budget: secondi massimi (durante un invio
    non si puo' far aspettare il gestionale). Ritorna quanti ne ha cancellati."""
    deleted, failed, first_error = 0, 0, ""
    deadline = time.monotonic() + budget if budget else None
    for path in list_modem_sms(modem):
        if deadline and time.monotonic() > deadline:
            print(f"[sms] pulizia della memoria interrotta dopo {budget} secondi: {deleted} cancellati", flush=True)
            break
        sms_id = path.rsplit("/", 1)[-1]
        if keep_id is not None and sms_id == str(keep_id):
            continue
        fields = parse_sms_detail(run(["mmcli", "-s", sms_id], timeout=10).stdout)
        pdu_type = fields.get("pdu type", "").lower()
        state = fields.get("state", "").lower()
        if "deliver" in pdu_type or state in ("received", "receiving"):
            if state == "receiving":
                continue  # SMS in arrivo (in piu' parti): si salva al giro dopo
            if not save_received(path, fields.get("number", ""), fields.get("text", ""), fields.get("timestamp", "")):
                continue  # non salvato nel database: resta sul modem
        res = run(["mmcli", "-m", modem, f"--messaging-delete-sms={sms_id}"], timeout=10)
        out = (res.stdout or "") + (res.stderr or "")
        if "successfully" in out.lower():
            deleted += 1
        else:
            failed += 1
            first_error = first_error or out.strip()[:300]
    if failed:
        # Il motivo serve a capire perche' il modem non libera la memoria (si stampa una volta per giro)
        print(f"[sms] {failed} SMS non cancellati dal modem: {first_error or 'nessuna risposta'}", flush=True)
    return deleted


def poll_received_sms():
    """Ogni 20 secondi: SMS ricevuti salvati nel database e cancellati dal modem,
    con quelli rimasti da invii interrotti (mai durante un invio)."""
    while True:
        try:
            modem = get_modem_index()
            if modem and send_lock.acquire(blocking=False):
                try:
                    n = purge_modem_storage(modem)
                    if n:
                        print(f"[sms] memoria del modem: {n} SMS cancellati", flush=True)
                finally:
                    send_lock.release()
        except Exception as exc:
            print(f"[sms] pulizia della memoria del modem non riuscita: {exc}", flush=True)
        try:
            prune()  # ricevuti mai confermati e destinatari ricordati oltre i giorni previsti
        except Exception as exc:
            print(f"[sms] pulizia dei ricevuti non riuscita: {exc}", flush=True)
        time.sleep(20)


def get_status():
    modem = get_modem_index()
    if modem is None:
        return {
            "modem_found": False,
            "signal": None,
            "registration": None,
            "operator": None,
            "access_tech": None,
            "state": None,
        }

    info = run(["mmcli", "-m", modem]).stdout
    fields = parse_mmcli_table(info)

    state = fields.get("state")

    if state == "disabled":
        if enable_modem(modem, attempts=1, wait_between=0):
            info = run(["mmcli", "-m", modem]).stdout
            fields = parse_mmcli_table(info)
            state = fields.get("state")

    signal_raw = fields.get("signal quality", "")
    signal_match = re.search(r"(\d+)\s*%", signal_raw)
    signal = signal_match.group(1) if signal_match else None

    return {
        "modem_found": True,
        "modem_index": modem,
        "signal": signal,
        "state": state,
        "registration": fields.get("registration"),
        "operator": fields.get("operator name"),
        "access_tech": fields.get("access tech"),
        "lock": fields.get("lock"),
        "sms_on_modem": len(list_modem_sms(modem)),
    }


def normalize_number(number):
    return re.sub(r"[\s\-().]", "", number or "")


def clean_text(text):
    # mmcli riceve testo e numero come text='...',number='...': un apice nel
    # testo chiuderebbe il valore e potrebbe cambiare il destinatario.
    return (text or "").strip().replace("'", "\u2019")


def mask_digits(text):
    """Nasconde le sequenze di 4 o più cifre (codici di accesso) nel testo salvato."""
    return re.sub(r"\d{4,}", lambda m: "•" * len(m.group(0)), text)


# Attesa massima di «mmcli --send» (SMS_SEND_TIMEOUT, secondi): i modem MBIM (es. Sierra EM7565) possono metterci piu'
# di un minuto anche per rispondere che l'invio e' fallito (21/12/2026: «Status.Failure» dopo 90 s in 4G); interrompere
# e ripetere l'invio faceva fallire SMS che stavano partendo
SEND_TIMEOUT = int(os.environ.get("SMS_SEND_TIMEOUT", "120"))
MAYBE_SENT = "MAYBE_SENT:"


def sms_state(sms_id):
    return parse_sms_detail(run(["mmcli", "-s", str(sms_id)], timeout=10).stdout).get("state", "").strip("'\" ").lower()


def send_sms(number, text):
    """Invia un SMS tramite il modem. Ritorna (successo, tentativi, dettaglio, errore)."""
    modem = get_modem_index()
    if modem is None:
        return False, 0, "nessun modem trovato", "nessun modem trovato"

    info = run(["mmcli", "-m", modem]).stdout
    fields = parse_mmcli_table(info)
    if fields.get("state") == "disabled":
        enable_modem(modem, attempts=2, wait_between=3)

    create = run([
        "mmcli", "-m", modem,
        f"--messaging-create-sms=text='{text}',number='{number}'"
    ])
    m = re.search(r"/SMS/(\d+)", create.stdout)
    if not m:
        detail = create.stdout + create.stderr
        return False, 0, "creazione SMS fallita: " + detail, "creazione SMS fallita"

    sms_id = m.group(1)

    max_attempts = 4
    last_detail = ""
    purged = False
    try:
        for attempt in range(1, max_attempts + 1):
            send = run(["mmcli", "-s", sms_id, "--send"], timeout=SEND_TIMEOUT)
            last_detail = send.stdout + send.stderr
            if "successfully sent" in send.stdout.lower():
                return True, attempt, last_detail, None
            # Il modem puo' aver inviato anche se mmcli non lo dice (risposta persa o comando interrotto): si guarda lo stato
            state = sms_state(sms_id)
            if state == "sent":
                print(f"[sms] invio confermato dallo stato del modem (tentativo {attempt})", flush=True)
                return True, attempt, f"state: sent ({last_detail.strip()[:200]})", None
            # Rifiuto del modem MBIM («Status.Failure»: tipicamente rete 4G che non accetta l'SMS, es. senza SMS su IMS):
            # dopo un'attesa lunga, ripetere non serve; si risponde subito cosi' il gestionale passa all'altro gateway
            if "libmbim.error.status.failure" in last_detail.lower().replace(" ", ""):
                print("[sms] il modem ha rifiutato l'invio (MBIM Failure): invio non riuscito", flush=True)
                return False, attempt, last_detail, ("MBIM Failure: il modem non e' riuscito a inviare (spesso in 4G senza SMS su IMS: "
                                                     "provare il modem in 3G, MM_ALLOWED_MODES)")
            # Comando interrotto: l'SMS puo' essere ancora in uscita. Si aspetta un poco; se resta «sending» non si
            # ripete l'invio (arriverebbe due volte) e si risponde «forse inviato» (il gestionale non prova l'altro gateway)
            if "timeout" in last_detail.lower() or "timed out" in last_detail.lower():
                for _ in range(4):
                    if state not in ("sending", "unknown", ""):
                        break
                    time.sleep(5)
                    state = sms_state(sms_id)
                if state == "sent":
                    print(f"[sms] invio confermato dal modem dopo l'attesa (tentativo {attempt})", flush=True)
                    return True, attempt, "state: sent (dopo l'attesa)", None
                if state != "stored":
                    print(f"[sms] invio senza esito dal modem (stato {state or 'sconosciuto'}): non si ripete", flush=True)
                    return False, attempt, last_detail, (f"{MAYBE_SENT} nessuna conferma dal modem dopo {SEND_TIMEOUT} s "
                                                         f"(stato {state or 'sconosciuto'}): l'SMS potrebbe essere partito")
                if attempt >= 2:
                    return False, attempt, last_detail, f'timeout: il modem non ha inviato in {SEND_TIMEOUT} s per due volte'
            # Memoria del modem piena: si svuota (ricevuti salvati nel database) e si riprova subito
            if "memoryfull" in last_detail.lower().replace(" ", ""):
                # Una sola pulizia per invio (al massimo 40 secondi): il gestionale aspetta la risposta
                n = 0 if purged else purge_modem_storage(modem, keep_id=sms_id, budget=40)
                purged = True
                if not n:
                    # Niente da liberare: inutile riprovare, si risponde subito cosi' il gestionale passa all'altro gateway
                    print("[sms] memoria del modem piena e non svuotabile: invio non riuscito", flush=True)
                    return False, attempt, last_detail, "MemoryFull: memoria del modem piena, nessun SMS cancellabile"
                print(f"[sms] memoria del modem piena: {n} SMS cancellati, riprovo", flush=True)
                continue
            # SMS rifiutato dalla rete (QMI «WmsCauseCode», errore 54): credito, centro servizi SMS (SMSC), SIM senza SMS o
            # numero non raggiungibile. Un solo nuovo tentativo (può essere un rifiuto momentaneo), poi si risponde subito:
            # quattro tentativi facevano aspettare il gestionale prima di passare all'altro gateway
            if "wmscausecode" in last_detail.lower().replace(" ", ""):
                if attempt >= 2:
                    print("[sms] SMS rifiutato dalla rete (WmsCauseCode): invio non riuscito", flush=True)
                    return False, attempt, last_detail, ("WmsCauseCode: la rete ha rifiutato l'SMS (credito della SIM, centro servizi SMS, "
                                                         "SIM senza SMS o numero non raggiungibile)")
            time.sleep(3)
    finally:
        # L'SMS inviato non serve più nel modem: lo storico è nel database
        run(["mmcli", "-m", modem, f"--messaging-delete-sms={sms_id}"])

    return False, max_attempts, last_detail, f"invio fallito dopo {max_attempts} tentativi"


# --- pagine -----------------------------------------------------------------

@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/login", methods=["GET", "POST"])
def login():
    if not auth.admin_configured():
        return render_template("login.html", error="Dashboard disattivata: imposta ADMIN_PASSWORD o ADMIN_PASSWORD_HASH.", disabled=True), 503

    error = None
    if request.method == "POST":
        ip = request.remote_addr
        if auth.login_locked(ip):
            error = "Troppi tentativi falliti. Riprova tra 15 minuti."
        elif auth.check_login(ip, request.form.get("username", ""), request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["admin"] = True
            return redirect(url_for("dashboard"))
        else:
            error = "Credenziali non valide."
    return render_template("login.html", error=error, disabled=False)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@auth.require_admin
def dashboard():
    return render_template("index.html", device=get_control_device())


# --- API ----------------------------------------------------------------------

@app.route("/api/status", methods=["GET"])
@auth.require_auth("read")
def api_status():
    return jsonify(get_status())


@app.route("/api/send-sms", methods=["POST"])
@auth.require_auth("send")
def api_send_sms():
    data = request.get_json(force=True, silent=True) or {}
    number = normalize_number(data.get("number"))
    text = clean_text(data.get("text"))
    # "private": true per i codici di accesso: nello storico le cifre vengono mascherate
    private = data.get("private") is True

    if not number or not text:
        return jsonify({"success": False, "error": "number e text sono richiesti"}), 400
    if not NUMBER_RE.match(number):
        return jsonify({"success": False, "error": "numero non valido (solo cifre, eventualmente con + iniziale)"}), 400
    if len(text) > MAX_TEXT_LENGTH:
        return jsonify({"success": False, "error": f"testo troppo lungo (max {MAX_TEXT_LENGTH} caratteri)"}), 400

    key = g.api_key
    key_id = key["id"] if key else None
    source = key["name"] if key else "dashboard"

    with send_lock:
        if key and count_sent_last_hour(key_id) >= key["max_per_hour"]:
            return jsonify({"success": False, "error": "limite orario di SMS raggiunto per questa chiave"}), 429

        success, attempts, detail, error = send_sms(number, text)
        # Testo mai conservato (anche quello non privato): restano esito, data e numero mascherato
        log_sent(number, "", success, attempts, detail, api_key_id=key_id, source=source)

    if success:
        return jsonify({"success": True, "detail": detail, "attempts": attempts}), 200
    # Esito incerto (il modem potrebbe aver inviato): 504 e maybe_sent, chi chiama non riprova altrove (SMS doppio)
    if error and error.startswith(MAYBE_SENT):
        return jsonify({"success": False, "maybe_sent": True, "error": error[len(MAYBE_SENT):].strip(), "detail": detail}), 504
    return jsonify({"success": False, "error": error, "detail": detail}), 500


@app.route("/api/modem/purge", methods=["POST"])
@auth.require_auth("read")
def api_modem_purge():
    """Svuota la memoria del modem (ricevuti salvati prima nello storico): dalla dashboard
    o con una chiave con il permesso «read» (es. il gestionale, quando un invio risponde
    «MemoryFull»). Sicuro: gli SMS ricevuti si cancellano solo dopo averli salvati."""
    modem = get_modem_index()
    if modem is None:
        return jsonify({"success": False, "error": "nessun modem trovato"}), 503
    with send_lock:
        deleted = purge_modem_storage(modem)
        left = len(list_modem_sms(modem))
    return jsonify({"success": True, "deleted": deleted, "left": left})


@app.route("/api/history/sent", methods=["GET"])
@auth.require_auth("read")
def api_history_sent():
    limit = min(request.args.get("limit", 50, type=int) or 50, 200)
    conn = db()
    rows = conn.execute(
        "SELECT id, number, text, success, attempts, detail, source, created_at "
        "FROM sent ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# Chiavi che ricevono anche le risposte dei numeri a cui nessuna chiave ha scritto (nomi separati da virgola)
INBOX_DEFAULT_KEYS = {n.strip() for n in os.environ.get("INBOX_DEFAULT_KEYS", "").split(",") if n.strip()}


def _inbox_caller():
    key = g.api_key
    if not key:
        return None, False
    return key["id"], key["name"] in INBOX_DEFAULT_KEYS


@app.route("/api/history/received", methods=["GET"])
@auth.require_auth("read")
def api_history_received():
    """Risposte ricevute: a ogni chiave solo quelle dei numeri a cui ha scritto per ultima (piu' quelle dei numeri
    sconosciuti per le chiavi in INBOX_DEFAULT_KEYS); la dashboard le vede tutte. Restano finche' non si confermano."""
    limit = min(request.args.get("limit", 50, type=int) or 50, 200)
    key_id, default_inbox = _inbox_caller()
    rows = received_for(key_id, default_inbox, limit=limit)
    if key_id is None:
        rows = list(reversed(rows))
    return jsonify(rows)


@app.route("/api/history/received/ack", methods=["POST"])
@auth.require_auth("read")
def api_history_received_ack():
    """Conferma delle risposte lette: si cancellano dal gateway (nessuno storico)."""
    data = request.get_json(force=True, silent=True) or {}
    ids = data.get("ids") if isinstance(data.get("ids"), list) else []
    key_id, default_inbox = _inbox_caller()
    return jsonify({"success": True, "deleted": ack_received(ids[:500], key_id, default_inbox)})


# --- gestione chiavi (solo dashboard) ---------------------------------------

@app.route("/api/keys", methods=["GET"])
@auth.require_admin
def api_keys_list():
    return jsonify(auth.list_keys())


@app.route("/api/keys", methods=["POST"])
@auth.require_admin
def api_keys_create():
    data = request.get_json(silent=True) or {}
    try:
        key = auth.create_key(
            data.get("name"),
            scopes=data.get("scopes") or "send",
            allowed_ips=data.get("allowed_ips") or "",
            max_per_hour=data.get("max_per_hour") or 30,
        )
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "key": key}), 201


@app.route("/api/keys/<int:key_id>", methods=["POST"])
@auth.require_admin
def api_keys_update(key_id):
    data = request.get_json(silent=True) or {}
    try:
        updated = auth.update_key(
            key_id=key_id,
            allowed_ips=data.get("allowed_ips"),
            max_per_hour=data.get("max_per_hour"),
            scopes=data.get("scopes"),
        )
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    if not updated:
        return jsonify({"success": False, "error": "chiave non trovata o revocata"}), 404
    return jsonify({"success": True})


@app.route("/api/keys/<int:key_id>/revoke", methods=["POST"])
@auth.require_admin
def api_keys_revoke(key_id):
    if not auth.revoke_key(key_id=key_id):
        return jsonify({"success": False, "error": "chiave non trovata o già revocata"}), 404
    return jsonify({"success": True})


# --- riga di comando ----------------------------------------------------------

def cli(argv):
    parser = argparse.ArgumentParser(prog="app.py", description="SMS gateway")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="avvia il server (predefinito)")

    keys = sub.add_parser("keys", help="gestione chiavi API").add_subparsers(dest="action", required=True)
    create = keys.add_parser("create", help="crea una chiave (la mostra una sola volta)")
    create.add_argument("name")
    create.add_argument("--scopes", default="send", help="send, read o send,read (predefinito: send)")
    create.add_argument("--ips", default="", help="IP o reti ammesse, es. 192.168.1.20,10.0.0.0/24")
    create.add_argument("--max-per-hour", type=int, default=30)
    keys.add_parser("list", help="elenca le chiavi")
    revoke = keys.add_parser("revoke", help="revoca una chiave")
    revoke.add_argument("name")
    update = keys.add_parser("update", help="cambia IP ammessi, limite orario e/o permessi di una chiave")
    update.add_argument("name")
    update.add_argument("--ips", default=None, help="nuovi IP/reti ammessi; stringa vuota = tutti")
    update.add_argument("--max-per-hour", type=int, default=None)
    update.add_argument("--scopes", default=None, help="send, read o send,read")

    args = parser.parse_args(argv)
    init_db()

    if args.command == "keys":
        if args.action == "create":
            try:
                key = auth.create_key(args.name, args.scopes, args.ips, args.max_per_hour)
            except ValueError as exc:
                print(f"Errore: {exc}", file=sys.stderr)
                return 1
            print(f"Chiave '{args.name}' creata. Copiala ora, non verra' piu' mostrata:\n\n{key}\n")
        elif args.action == "list":
            for k in auth.list_keys():
                stato = f"REVOCATA {k['revoked_at']}" if k["revoked_at"] else "attiva"
                print(f"{k['id']:>3}  {k['name']:<20} {k['key_prefix']}...  {k['scopes']:<10} "
                      f"{k['max_per_hour']}/h  ip: {k['allowed_ips'] or 'tutti'}  "
                      f"ultimo uso: {k['last_used_at'] or '-'} da {k['last_used_ip'] or '-'}  {stato}")
        elif args.action == "update":
            try:
                if not auth.update_key(name=args.name, allowed_ips=args.ips, max_per_hour=args.max_per_hour, scopes=args.scopes):
                    print("Chiave non trovata o revocata", file=sys.stderr)
                    return 1
            except ValueError as exc:
                print(f"Errore: {exc}", file=sys.stderr)
                return 1
            print(f"Chiave '{args.name}' aggiornata")
        elif args.action == "revoke":
            if not auth.revoke_key(name=args.name):
                print("Chiave non trovata o gia' revocata", file=sys.stderr)
                return 1
            print(f"Chiave '{args.name}' revocata")
        return 0

    serve()
    return 0


def serve():
    from waitress import serve as waitress_serve

    if not auth.admin_configured():
        print("[app] ATTENZIONE: ADMIN_PASSWORD non impostata, dashboard disattivata (le API con chiave funzionano)")
    threading.Thread(target=poll_received_sms, daemon=True).start()
    port = int(os.environ.get("PORT", "5000"))
    print(f"[app] in ascolto sulla porta {port}")
    waitress_serve(app, host="0.0.0.0", port=port, threads=8)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
