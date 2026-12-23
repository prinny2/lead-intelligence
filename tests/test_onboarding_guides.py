"""The setup guides must work exactly as printed: copy, put the key in, send, lead stored for the account."""

import json
import logging
import os
import re
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from app.auth import ClientInfo
from app.main import app
from app.routes.onboarding import _GUIDES
from app.routes.webhook import _parse_rdstation
from app.services import load_leads

KEY = "ls_chave_inventada_123"
OTHER_KEY = "ls_outra_chave_inventada_456"
ACCOUNTS = {KEY: "conta-a@example.com", OTHER_KEY: "conta-b@example.com"}

# What a customer's form would put in each field of the examples
LEAD_VALUES = {
    "name": "Maria Teste",
    "city": "Fortaleza",
    "monthly_bill": "1.250,90",
    "property_type": "comercial",
    "goal": "economia",
}


def _fake_lookup(api_key: str) -> ClientInfo | None:
    email = ACCOUNTS.get(api_key)
    return ClientInfo(client_id=email, client_name=email, tier="starter") if email else None


def _js_guides(html: str) -> dict:
    """Read the GUIDES object of the page the way a browser would."""
    source = re.search(r"const GUIDES = (\{.*?\n\});\n", html, re.S).group(1)
    tokens = re.findall(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|\w+(?=:)|[{}\[\],:]|\s+|.", source)
    out = []
    for token in tokens:
        if len(token) > 1 and token[0] == token[-1] == "'":
            body = re.sub(r'\\.|"', lambda m: {'"': '\\"', "\\'": "'"}.get(m[0], m[0]), token[1:-1])
            token = f'"{body}"'
        elif re.fullmatch(r"\w+", token):
            token = f'"{token}"'
        out.append(token)
    # A raw line break inside a string is a syntax error in JavaScript, and in JSON as well
    return json.loads("".join(out))


def _fill_body(body: str) -> dict:
    """Put lead values in the example: first in the {{placeholders}}, then in the sample values."""
    body = re.sub(r'"(\w+)": ("?)\{\{[^}]*\}\}\2', lambda m: f'"{m[1]}": {m[2]}{LEAD_VALUES[m[1]]}{m[2]}', body)
    return {field: LEAD_VALUES[field] for field in json.loads(body)}


def _request_from_example(code: str) -> tuple[str, dict, dict]:
    """Turn the printed example into (url, headers, body), adding nothing that is not printed."""
    code = code.replace("SUA_CHAVE_AQUI", KEY)

    if code.startswith("curl "):
        args = shlex.split(code)
        headers = dict(args[i + 1].split(": ", 1) for i, a in enumerate(args) if a == "-H")
        return args[3], headers, _fill_body(args[args.index("-d") + 1])

    if code.startswith("POST "):
        head, body = code.split("\n\n", 1)
        first, *header_lines = head.split("\n")
        return first.split(" ", 1)[1], dict(h.split(": ", 1) for h in header_lines), _fill_body(body)

    # RD Station: the customer only pastes the URL and creates the cf_ fields; RD Station builds the body
    url = re.search(r"^https://\S+$", code, re.M).group(0)
    fields = {src: LEAD_VALUES[dst] for src, dst in re.findall(r"^(cf_\w+) +→ (\w+)$", code, re.M)}
    return url, {}, _rdstation_message(**fields)


def _rdstation_message(**contact) -> dict:
    """The message in RD Station's docs: https://developers.rdstation.com/reference/webhooks-payload-mkt"""
    return {
        "event_type": "WEBHOOK.CONVERTED",
        "entity_type": "CONTACT",
        "event_identifier": "formulario-de-teste",
        "timestamp": "2018-03-13T14:09:02.724-03:00",
        "event_timestamp": "2018-03-13T14:07:04.254-03:00",
        "contact": {
            "uuid": "00000000-0000-0000-0000-000000000000",
            "email": "maria@example.com",
            "name": LEAD_VALUES["name"],
            "city": LEAD_VALUES["city"],
            "tags": ["tag 1", "tag 2"],
            "company": {"name": "Empresa Teste"},
            "funnel": {"name": "default", "lifecycle_stage": "Lead", "opportunity": False},
            **contact,
        },
    }


class GuideTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        env = {
            "LEADS_FILE": os.path.join(temp_dir.name, "leads.jsonl"),
            # Some other key configured, so /lead is not in open mode
            "API_KEYS": json.dumps([{"key": "ls_chave_do_ambiente", "client_id": "ambiente"}]),
            "GOOGLE_CLOUD_PROJECT": "",
            "RESEND_API_KEY": "",
        }
        for patcher in (
            patch.dict(os.environ, env),
            patch("app.auth._lookup_api_key_firestore", side_effect=_fake_lookup),
            patch("app.routes.webhook.get_ai_qualification_with_solar", return_value=(None, None)),
            patch("app.routes.leads.get_ai_qualification_with_solar", return_value=(None, None)),
            patch("app.routes.leads.push_lead_result_to_sheet"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def _clear_leads(self) -> None:
        Path(os.environ["LEADS_FILE"]).unlink(missing_ok=True)

    def _stored_lead(self):
        leads = load_leads()
        self.assertEqual(len(leads), 1)
        return leads[0]


class GuideExamplesTests(GuideTestCase):
    def _assert_example_works(self, code: str) -> None:
        url, headers, body = _request_from_example(code)
        parts = urlsplit(url)
        if parts.path == "/lead":
            body["monthly_bill"] = 1250.9  # /lead takes a number, as its example shows
        response = self.client.post(f"{parts.path}?{parts.query}", headers=headers, content=json.dumps(body))
        self.assertEqual(response.status_code, 200, response.text)
        lead = self._stored_lead()
        self.assertEqual(lead.org_id, ACCOUNTS[KEY])
        self.assertEqual(
            (lead.name, lead.city, lead.monthly_bill, lead.property_type),
            ("Maria Teste", "Fortaleza", 1250.9, "comercial"),
        )

    def test_google_forms_example(self) -> None:
        self._assert_example_works(_GUIDES["google_forms"]["code"])

    def test_meta_ads_example(self) -> None:
        self._assert_example_works(_GUIDES["meta_ads"]["code"])

    def test_rdstation_example(self) -> None:
        self._assert_example_works(_GUIDES["rdstation"]["code"])

    def test_zapier_make_example(self) -> None:
        self._assert_example_works(_GUIDES["zapier_make"]["code"])

    def test_manual_example(self) -> None:
        self._assert_example_works(_GUIDES["manual"]["code"])

    def test_every_guide_has_an_example_test(self) -> None:
        for name in _GUIDES:
            self.assertTrue(hasattr(self, f"test_{name}_example"), name)

    def test_steps_tell_where_the_key_goes(self) -> None:
        for name, guide in _GUIDES.items():
            with self.subTest(guide=name):
                self.assertRegex(" ".join(guide["steps"]), r"X-API-Key|\?api_key=SUA_CHAVE_AQUI")

    def test_steps_ask_for_json_body(self) -> None:
        # Zapier can also send a form, which /webhook/form refuses
        for name, guide in _GUIDES.items():
            if "Webhook by Zapier" in " ".join(guide["steps"]):
                with self.subTest(guide=name):
                    self.assertIn("m Payload Type, escolha json", " ".join(guide["steps"]))
        self.assertIn("no Make, envie o corpo (body) em JSON", " ".join(_GUIDES["zapier_make"]["steps"]))

    def test_page_and_python_guides_are_the_same(self) -> None:
        self.assertEqual(_js_guides(self.client.get("/onboarding").text), _GUIDES)


class WebhookAccountTests(GuideTestCase):
    ROUTES = ("/webhook/form", "/webhook/form/raw", "/webhook/rdstation")
    BODY = {"name": "Maria Teste", "city": "Fortaleza", "monthly_bill": 480}

    def _org_for(self, route: str, query: str = "", headers: dict | None = None) -> str | None:
        self._clear_leads()
        response = self.client.post(route + query, headers=headers, json=self.BODY)
        self.assertEqual(response.status_code, 200, response.text)
        return self._stored_lead().org_id

    def test_key_in_header_or_url(self) -> None:
        for route in self.ROUTES:
            with self.subTest(route=route):
                self.assertEqual(self._org_for(route, headers={"X-API-Key": KEY}), ACCOUNTS[KEY])
                self.assertEqual(self._org_for(route, f"?api_key={KEY}"), ACCOUNTS[KEY])

    def test_header_wins_over_url(self) -> None:
        for route in self.ROUTES:
            with self.subTest(route=route):
                org = self._org_for(route, f"?api_key={OTHER_KEY}", {"X-API-Key": KEY})
                self.assertEqual(org, ACCOUNTS[KEY])

    def test_valid_url_key_still_works_with_unknown_header(self) -> None:
        for route in self.ROUTES:
            with self.subTest(route=route):
                org = self._org_for(route, f"?api_key={KEY}", {"X-API-Key": "SUA_CHAVE_AQUI"})
                self.assertEqual(org, ACCOUNTS[KEY])

    def test_key_from_the_environment(self) -> None:
        # The same keys /lead accepts, or the account would not see the lead in its own list
        for route in self.ROUTES:
            with self.subTest(route=route):
                self.assertEqual(self._org_for(route, headers={"X-API-Key": "ls_chave_do_ambiente"}), "ambiente")
                self.assertEqual(self._org_for(route, "?api_key=ls_chave_do_ambiente"), "ambiente")

    def test_access_log_hides_the_key_in_the_url(self) -> None:
        access = logging.getLogger("uvicorn.access")
        with self.assertLogs(access, "INFO") as logs:
            for path in (f"/webhook/rdstation?api_key={KEY}", f"/webhook/rdstation?x=1&api_key={KEY}&y=2", "/leads?page=2"):
                access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "POST", path, "1.1", 200)
        text = "\n".join(logs.output)
        self.assertNotIn(KEY, text)
        self.assertIn("/webhook/rdstation?api_key=*** HTTP/1.1", text)
        self.assertIn("?x=1&api_key=***&y=2 HTTP/1.1", text)
        self.assertIn("/leads?page=2 HTTP/1.1", text)

    def test_wrong_or_missing_key_keeps_lead_without_account(self) -> None:
        for route in self.ROUTES:
            with self.subTest(route=route):
                self.assertIsNone(self._org_for(route))
                self.assertIsNone(self._org_for(route, "?api_key="))
                self.assertIsNone(self._org_for(route, "?api_key=ls_errada"))
                self.assertIsNone(self._org_for(route, headers={"X-API-Key": "ls_errada"}))


class WebhookAmountTests(GuideTestCase):
    AMOUNTS = {
        "1.250,90": 1250.9,
        "450,00": 450.0,
        "450.00": 450.0,
        "1250.9": 1250.9,
        "R$ 1.250,90": 1250.9,
        "1.250": 1250.0,
        "1,250.90": 1250.9,
        "1,250": 1250.0,
        "12.500.000": 12500000.0,
        "12,500,000": 12500000.0,
        "0,500": 0.5,
        "450,5": 450.5,
        "450": 450.0,
        "não sei": 0.0,
        "nan": 0.0,
        "inf": 0.0,
        "1e999": 0.0,
        "-450,00": 0.0,
        "-1.250": 0.0,
    }

    def test_form_amounts_in_every_accepted_field(self) -> None:
        for field in ("monthly_bill", "conta_de_luz", "conta", "bill"):
            for text, expected in self.AMOUNTS.items():
                with self.subTest(field=field, text=text):
                    self._clear_leads()
                    self.client.post("/webhook/form", json={"nome": "Maria", "cidade": "Natal", field: text})
                    self.assertEqual(self._stored_lead().monthly_bill, expected)

    def test_form_amounts_sent_as_numbers(self) -> None:
        for number, expected in {"450": 450.0, "480.125": 480.125, "-450": 0.0, "1e999": 0.0}.items():
            with self.subTest(number=number):
                self._clear_leads()
                body = f'{{"nome": "Maria", "cidade": "Natal", "monthly_bill": {number}}}'
                self.client.post("/webhook/form", headers={"Content-Type": "application/json"}, content=body)
                self.assertEqual(self._stored_lead().monthly_bill, expected)

    def test_rdstation_amounts(self) -> None:
        for raw, expected in {**self.AMOUNTS, 450.5: 450.5, "": 0.0}.items():
            with self.subTest(raw=raw):
                self.assertEqual(_parse_rdstation({"payload": {"cf_conta_de_luz": raw}})["monthly_bill"], expected)


class RDStationMessageTests(GuideTestCase):
    def _goal_for(self, message: dict) -> str:
        self._clear_leads()
        response = self.client.post(f"/webhook/rdstation?api_key={KEY}", json=message)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["processed"], response.text)
        lead = self._stored_lead()
        self.assertEqual(lead.org_id, ACCOUNTS[KEY])
        return lead.goal

    def test_goal_comes_from_field_then_tag_then_default(self) -> None:
        without_tags = _rdstation_message(cf_objetivo="economia")
        del without_tags["contact"]["tags"]
        for message, expected in (
            (_rdstation_message(cf_objetivo="economia"), "economia"),
            (_rdstation_message(cf_objetivo="economia", tags=[]), "economia"),
            (without_tags, "economia"),
            (_rdstation_message(), "tag 1"),
            (_rdstation_message(tags=[]), "instalar energia solar"),
        ):
            with self.subTest(contact=message["contact"]):
                self.assertEqual(self._goal_for(message), expected)

    def test_other_events_are_still_ignored(self) -> None:
        message = {**_rdstation_message(), "event_type": "WEBHOOK.MARKED_OPPORTUNITY"}
        response = self.client.post(f"/webhook/rdstation?api_key={KEY}", json=message)
        self.assertEqual((response.status_code, response.json()["processed"]), (200, False))
        self.assertEqual(load_leads(), [])


if __name__ == "__main__":
    unittest.main()
