"""Invio con il comando del modem interrotto (timeout): stato dell'SMS prima di ripetere. Avvio: python3 -m unittest discover -s tests"""
import os
import sys
import tempfile
import unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.setdefault("ADMIN_PASSWORD", "password-di-prova")
os.environ.setdefault("SECRET_KEY", "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as gateway  # noqa: E402
from storage import init_db  # noqa: E402

init_db()
SEND = gateway.send_sms


def modem(states, send_out="timeout"):
    """states: stati successivi restituiti da «mmcli -s N»; send_out: uscita di --send"""
    calls = {"send": 0}
    seq = list(states)

    def run(cmd, timeout=20):
        last = cmd[-1]
        if last.startswith("--messaging-create-sms"):
            return mock.Mock(stdout="Successfully created new SMS: /org/freedesktop/ModemManager1/SMS/5", stderr="")
        if last == "--send":
            calls["send"] += 1
            return mock.Mock(stdout="", stderr=send_out)
        if cmd[1] == "-s":
            st = seq.pop(0) if len(seq) > 1 else seq[0]
            return mock.Mock(stdout=f"  | pdu type: submit\n  |    state: {st}", stderr="")
        return mock.Mock(stdout="", stderr="")
    return run, calls


class TimeoutTest(unittest.TestCase):
    def go(self, run):
        with mock.patch.object(gateway, "get_modem_index", return_value="0"), mock.patch.object(gateway, "run", side_effect=run), \
                mock.patch.object(gateway.time, "sleep"):
            return SEND("+393331234567", "x")

    def test_partito_nonostante_il_timeout(self):
        run, calls = modem(["sent"])
        ok, _, _, err = self.go(run)
        self.assertTrue(ok)
        self.assertEqual(calls["send"], 1)

    def test_partito_dopo_l_attesa(self):
        run, calls = modem(["sending", "sending", "sent"])
        ok, _, _, _ = self.go(run)
        self.assertTrue(ok)
        self.assertEqual(calls["send"], 1)

    def test_ancora_in_uscita_non_si_ripete(self):
        run, calls = modem(["sending"])
        ok, _, _, err = self.go(run)
        self.assertFalse(ok)
        self.assertTrue(err.startswith(gateway.MAYBE_SENT))
        self.assertEqual(calls["send"], 1)

    def test_rimasto_in_memoria_si_riprova_una_volta(self):
        run, calls = modem(["stored"])
        ok, _, _, err = self.go(run)
        self.assertFalse(ok)
        self.assertEqual(calls["send"], 2)
        self.assertIn("per due volte", err)

    def test_mbim_failure_subito(self):
        run, calls = modem(["stored"], send_out="error: couldn't send the SMS: 'GDBus.Error:org.freedesktop.libmbim.Error.Status.Failure: Couldn't send SMS part: Failure'")
        ok, _, _, err = self.go(run)
        self.assertFalse(ok)
        self.assertEqual(calls["send"], 1)
        self.assertTrue(err.startswith("MBIM Failure"))

    def test_api_forse_inviato_504(self):
        import auth
        key = auth.create_key("prova-timeout")
        client = gateway.app.test_client()
        with mock.patch.object(gateway, "send_sms", return_value=(False, 1, "timeout", gateway.MAYBE_SENT + " nessuna conferma")):
            res = client.post("/api/send-sms", json={"number": "+393331234567", "text": "ciao"}, headers={"Authorization": f"Bearer {key}"})
        self.assertEqual(res.status_code, 504)
        j = res.get_json()
        self.assertTrue(j["maybe_sent"])
        self.assertEqual(j["error"], "nessuna conferma")


if __name__ == "__main__":
    unittest.main()
