import importlib.util
import json
import unittest
import urllib.error
from datetime import date, datetime, timezone
from email.message import Message
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "capture" / "capture_rfps.py"
SPEC = importlib.util.spec_from_file_location("capture_rfps", MODULE_PATH)
RFPS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RFPS)
CONFIG = json.loads(RFPS.CONFIG_PATH.read_text(encoding="utf-8"))
TODAY = date(2026, 11, 25)


def ted_notice(number, title, description="", notice_type="cn-standard", deadline=None, procedure=None, published="2026-11-10+01:00"):
    return {
        "publication-number": number,
        "procedure-identifier": procedure,
        "notice-title": {"eng": title},
        "description-lot": {"pol": [description]},
        "buyer-name": {"pol": ["Lotnicza Akademia"]},
        "buyer-country": ["POL"],
        "publication-date": published,
        "deadline-receipt-tender-date-lot": [deadline] if deadline else None,
        "notice-type": notice_type,
        "links": {"html": {"ENG": f"https://ted.europa.eu/en/notice/-/detail/{number}"}},
        "estimated-value-lot": ["343389"],
        "estimated-value-cur-lot": ["EUR"],
    }


class RelevanceTests(unittest.TestCase):
    def setUp(self):
        self.relevance = RFPS.Relevance(CONFIG)

    def test_keeps_aviation_software_and_names_competitors(self):
        terms, competitors = self.relevance.assess(
            "Poland – Database and operating software package – navigation products",
            "Supply of ForeFlight Dispatch or equivalent and Jeppesen aeronautical charts",
        )
        self.assertIn("Aeronautical charts", terms)
        self.assertEqual(competitors, ["Jeppesen", "ForeFlight"])

    def test_rejects_surnames_and_lookalike_terms_without_aviation_context(self):
        self.assertIsNone(self.relevance.assess("Denmark – Construction work – Jeppesen totalentreprise", "Byggeri af skole"))
        self.assertIsNone(self.relevance.assess("RFI - Computer Aided Dispatch system Next Generation", "Police and fire dispatch"))

    def test_rejects_drone_survey_and_travel_noise(self):
        self.assertIsNone(self.relevance.assess("Mapping drone for aerial survey", "UAV flight planning software for imagery"))
        self.assertIsNone(self.relevance.assess("Air fares for flight planning workshop", "Travel management for staff flights"))

    def test_trusted_full_text_match_requires_aviation_context(self):
        self.assertEqual(self.relevance.assess("Aviation ground support software package", "", trusted_match="electronic flight bag"), (["EFB"], []))
        self.assertIsNone(self.relevance.assess("Low-floor buses", "", trusted_match="electronic flight bag"))

    def test_focus_ranks_eff_before_planning_efb_and_charts(self):
        eff = self.relevance.assess("Electronic flight folder for A320 fleet", "Includes EFB tablets and flight planning integration")
        self.assertEqual(self.relevance.focus(eff[0]), "eff")
        briefing = self.relevance.assess("Crew briefing and operational flight plan delivery", "airline")
        self.assertEqual(self.relevance.focus(briefing[0]), "eff")
        planning = self.relevance.assess("Germany – Software – Flugplanung System", "Luftfahrt")
        self.assertEqual(self.relevance.focus(planning[0]), "planning")
        polish = self.relevance.assess("Poland – System do planowania lotów", "oprogramowanie")
        self.assertEqual(self.relevance.focus(polish[0]), "planning")
        charts = self.relevance.assess("Navigation database updates", "aircraft")
        self.assertEqual(self.relevance.focus(charts[0]), "adjacent")
        self.assertEqual(self.relevance.focus(["EFB"]), "efb")


class StatusTests(unittest.TestCase):
    def test_deadline_and_undated_open_notices_age_out(self):
        self.assertEqual(RFPS.status_from_deadline(date(2026, 12, 1), TODAY), "open")
        self.assertEqual(RFPS.status_from_deadline(date(2026, 11, 24), TODAY), "closed")
        self.assertEqual(RFPS.status_from_deadline(None, TODAY, published=date(2026, 11, 1)), "open")
        self.assertEqual(RFPS.status_from_deadline(None, TODAY, published=date(2026, 8, 1)), "closed")

    def test_ted_notice_types_map_to_lifecycle(self):
        self.assertEqual(RFPS.ted_status("pin-only", None, TODAY), "planned")
        self.assertEqual(RFPS.ted_status("can-standard", None, TODAY), "awarded")
        self.assertEqual(RFPS.ted_status("veat", None, TODAY), "awarded")
        self.assertEqual(RFPS.ted_status("cn-standard", date(2026, 12, 14), TODAY), "open")
        self.assertEqual(RFPS.ted_status("corr", None, TODAY), "unknown")


class SourceNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.relevance = RFPS.Relevance(CONFIG)

    def test_ted_groups_notices_by_procedure_and_keeps_latest(self):
        self.assertIsNone(RFPS.normalize_ted(ted_notice("9-2026", "Germany – Aerial mapping services – Bildflugprogramm Flugplanung"), "Flugplanung", self.relevance, TODAY))
        self.assertIsNone(RFPS.normalize_ted(ted_notice("8-2026", "Sweden – Air transport services – Flygresor", "Jeppesen"), "Jeppesen", self.relevance, TODAY))
        self.assertIsNotNone(RFPS.normalize_ted(ted_notice("7-2026", "Netherlands – IT services: consulting, software development – Military Flight Planning Tool"), "flight planning", self.relevance, TODAY))
        responses = {
            "electronic flight bag": {"notices": [
                ted_notice("1-2026", "Poland – Aviation ground support software package – EFB licences", procedure="proc-1", deadline="2026-12-14+01:00"),
            ]},
            "Jeppesen": {"notices": [
                ted_notice("2-2026", "Poland – Aviation ground support software package – EFB licences", "Jeppesen FliteDeck", "can-standard", procedure="proc-1", published="2026-11-20+01:00"),
                ted_notice("3-2026", "Denmark – Construction work – Jeppesen", "Byggeri"),
            ]},
        }

        def fetch(url, payload):
            phrase = payload["query"].split('"')[1]
            self.assertIn("procedure-identifier", payload["fields"])
            return responses.get(phrase, {"notices": []})

        original_sleep = RFPS.time.sleep
        RFPS.time.sleep = lambda _: None
        try:
            items = RFPS.capture_ted(CONFIG, self.relevance, date(2024, 11, 25), TODAY, fetch=fetch)
        finally:
            RFPS.time.sleep = original_sleep
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["status"], "awarded")
        self.assertEqual(item["native_id"], "proc-1")
        self.assertEqual(item["competitors"], ["Jeppesen"])
        self.assertEqual(item["value"], {"amount": 343389.0, "currency": "EUR"})
        self.assertTrue(item["url"].endswith("2-2026"))

    def test_find_tender_follows_only_same_origin_pages_and_records_cursor(self):
        first = {
            "releases": [{
                "id": "100-2026",
                "ocid": "ocds-h6vhtk-0001",
                "date": "2026-11-20T09:00:00Z",
                "tag": ["tender"],
                "buyer": {"name": "Civil Aviation Authority"},
                "tender": {
                    "title": "Electronic flight bag platform",
                    "description": "EFB software for flight crew",
                    "status": "active",
                    "tenderPeriod": {"endDate": "2027-01-08T15:00:00Z"},
                    "value": {"amount": 250000, "currency": "GBP"},
                },
            }],
            "links": {"next": f"{RFPS.FIND_TENDER_URL}?cursor=abc"},
        }
        second = {
            "releases": [{"id": "101-2026", "ocid": "ocds-x", "tag": ["tender"], "tender": {"title": "Tennis courts", "description": ""}}],
            "links": {"next": "https://attacker.example/api"},
        }
        requested = []

        def fetch(url):
            requested.append(url)
            return first if len(requested) == 1 else second

        cursor = {}
        original_sleep = RFPS.time.sleep
        RFPS.time.sleep = lambda _: None
        try:
            items = RFPS.capture_find_tender(
                CONFIG, self.relevance, date(2024, 11, 25), TODAY, fetch=fetch,
                start=datetime(2026, 11, 24, tzinfo=timezone.utc), end=datetime(2026, 11, 25, tzinfo=timezone.utc), cursor=cursor,
            )
        finally:
            RFPS.time.sleep = original_sleep
        self.assertEqual(len(requested), 2)
        self.assertEqual([item["title"] for item in items], ["Electronic flight bag platform"])
        self.assertEqual(items[0]["status"], "open")
        self.assertEqual(items[0]["deadline"], "2027-01-08")
        self.assertEqual(items[0]["value"], {"amount": 250000.0, "currency": "GBP"})
        self.assertEqual(cursor, {"scanned_to": "2026-11-25T00:00:00+00:00", "complete": True, "pages": 2})

    def test_find_tender_keeps_completed_days_and_resumes_after_failure_or_budget(self):
        release = {"id": "1", "ocid": "ocds-1", "date": "2026-11-20", "tag": ["tender"], "tender": {"title": "Electronic flight bag", "description": "aircraft EFB"}}
        calls = []

        def failing(url):
            calls.append(url)
            if len(calls) == 2:
                raise RuntimeError("HTTP 429 from www.find-tender.service.gov.uk")
            return {"releases": [release], "links": {}}

        original_sleep = RFPS.time.sleep
        RFPS.time.sleep = lambda _: None
        try:
            start = datetime(2026, 11, 20, tzinfo=timezone.utc)
            end = datetime(2026, 11, 23, tzinfo=timezone.utc)
            cursor = {}
            items = RFPS.capture_find_tender(CONFIG, self.relevance, date(2024, 11, 25), TODAY, fetch=failing, start=start, end=end, cursor=cursor)
            self.assertEqual(len(items), 1)
            self.assertEqual((cursor["scanned_to"], cursor["complete"]), ("2026-11-21T00:00:00+00:00", False))
            self.assertIn("429", cursor["error"])
            with self.assertRaises(RuntimeError):
                RFPS.capture_find_tender(CONFIG, self.relevance, date(2024, 11, 25), TODAY, fetch=lambda _url: (_ for _ in ()).throw(RuntimeError("HTTP 503")), start=start, end=end)
            budget = {}
            endless = lambda _url: {"releases": [], "links": {"next": f"{RFPS.FIND_TENDER_URL}?cursor=more"}}
            RFPS.capture_find_tender(CONFIG, self.relevance, date(2024, 11, 25), TODAY, fetch=endless, start=start, end=end, cursor=budget, max_pages=3)
            self.assertEqual((budget["scanned_to"], budget["complete"], budget["pages"]), ("2026-11-20T00:00:00+00:00", False, 3))
        finally:
            RFPS.time.sleep = original_sleep

    def test_find_tender_award_and_cancellation_states(self):
        base = {"tender": {"title": "Flight planning system", "status": "active"}, "tag": ["award", "contract"]}
        self.assertEqual(RFPS.find_tender_status(base, None, TODAY, None), "awarded")
        self.assertEqual(RFPS.find_tender_status({"tag": ["tender"], "tender": {"status": "cancelled"}}, None, TODAY, None), "cancelled")
        self.assertEqual(RFPS.find_tender_status({"tag": ["planning"], "tender": {}}, None, TODAY, None), "planned")

    def test_canadabuys_and_world_bank_rows(self):
        row = {
            "title-titre-eng": "Electronic Flight Bag solution for RCAF transport fleet",
            "tenderDescription-descriptionAppelOffres-eng": "Aircraft EFB software and tablets",
            "referenceNumber-numeroReference": "cb-1",
            "publicationDate-datePublication": "2026-11-13",
            "tenderClosingDate-appelOffresDateCloture": "2026-12-08T14:00:00",
            "tenderStatus-appelOffresStatut-eng": "Open",
            "noticeType-avisType-eng": "Request for Proposal",
            "contractingEntityName-nomEntitContractante-eng": "Department of National Defence",
            "noticeURL-URLavis-eng": "https://canadabuys.canada.ca/en/tender-opportunities/tender-notice/cb-1",
        }
        canada = RFPS.normalize_canadabuys(row, self.relevance, TODAY)
        self.assertEqual((canada["status"], canada["region"], canada["deadline"]), ("open", "North America", "2026-12-08"))
        notice = {
            "id": "OP1",
            "notice_type": "Contract Award",
            "bid_description": "Flight planning system for national airline",
            "notice_text": "<p>Aviation <strong>flight planning</strong></p>",
            "project_ctry_name": "Viet Nam",
            "regionname": "East Asia and Pacific",
            "noticedate": "10-Jul-2026",
        }
        world_bank = RFPS.normalize_world_bank(notice, self.relevance, TODAY)
        self.assertEqual((world_bank["status"], world_bank["region"], world_bank["published"]), ("awarded", "Asia-Pacific", "2026-07-10"))
        self.assertNotIn("<", world_bank["summary"])


class NationalAndPortalTests(unittest.TestCase):
    def setUp(self):
        self.relevance = RFPS.Relevance(CONFIG)

    def test_secop_maps_state_airline_efb_and_award_supplier(self):
        row = {
            "entidad": "SERVICIO AEREO A TERRITORIOS NACIONALES SATENA",
            "id_del_proceso": "CO1.REQ.1",
            "nombre_del_procedimiento": "Licenciamiento de plataforma de malet\u00edn electr\u00f3nico de vuelo para pilotos",
            "descripci_n_del_procedimiento": "EFB para aeronaves ATR",
            "fecha_de_publicacion_del": "2025-04-14T00:00:00.000",
            "fecha_de_recepcion_de": "2025-04-30T10:00:00.000",
            "estado_del_procedimiento": "Seleccionado",
            "adjudicado": "Si",
            "valor_total_adjudicacion": "120000000",
            "nombre_del_proveedor": "Proveedor Aviaci\u00f3n SAS",
            "urlproceso": {"url": "https://community.secop.gov.co/STS/Users/Login/Index"},
        }
        item = RFPS.normalize_secop(row, self.relevance, TODAY)
        self.assertEqual((item["status"], item["region"], item["country"]), ("awarded", "Latin America", "COL"))
        self.assertEqual(item["supplier"], "Proveedor Aviaci\u00f3n SAS")
        self.assertEqual(item["value"], {"amount": 120000000.0, "currency": "COP"})
        self.assertNotIn("Login", item["url"])
        self.assertEqual(self.relevance.focus(item["matched_terms"]), "efb")
        tickets = {**row, "nombre_del_procedimiento": "Suministro de tiquetes a\u00e9reos para planificaci\u00f3n de vuelos", "descripci_n_del_procedimiento": ""}
        self.assertIsNone(RFPS.normalize_secop(tickets, self.relevance, TODAY))

    def test_pncp_keeps_partial_results_and_fails_only_when_every_search_fails(self):
        row = {
            "numero_controle_pncp": "001-2025",
            "description": "Assinatura anual do aplicativo ForeFlight para pilotos da aeronave",
            "orgao_nome": "MINISTERIO DA JUSTICA",
            "data_publicacao_pncp": "2025-10-03T10:00:00",
            "data_fim_recebimento_propostas": "2025-10-20T10:00:00",
            "item_url": "/compras/00394494000136/2025/1151",
            "tem_resultado": True,
            "fornecedor_nome": "CYBER WAN TECNOLOGIA",
            "valor_total_homologado": 25000,
        }
        calls = []

        def flaky(url):
            calls.append(url)
            if len(calls) % 2 == 0:
                raise RuntimeError("RemoteDisconnected from pncp.gov.br")
            return {"items": [row]}

        items = RFPS.capture_pncp(CONFIG, self.relevance, date(2024, 1, 1), TODAY, fetch=flaky, pause=0)
        self.assertTrue(items)
        item = items[0]
        self.assertEqual((item["status"], item["supplier"], item["competitors"]), ("awarded", "CYBER WAN TECNOLOGIA", ["ForeFlight"]))
        self.assertEqual(item["url"], "https://pncp.gov.br/app/editais/00394494000136/2025/1151")
        with self.assertRaises(RuntimeError):
            RFPS.capture_pncp(CONFIG, self.relevance, date(2024, 1, 1), TODAY, fetch=lambda _url: (_ for _ in ()).throw(RuntimeError("down")), pause=0)
        whiteboard = {**row, "description": "Aquisi\u00e7\u00e3o de quadro branco para aux\u00edlio dos planejamentos de voo da aeronave", "fornecedor_nome": ""}
        self.assertIsNone(RFPS.normalize_pncp({**whiteboard, "description": whiteboard["description"].replace("planejamentos", "planejamento")}, self.relevance, TODAY))

    def test_portal_scan_finds_eff_links_and_reports_blocked_pages(self):
        page = """<html><body><ul>
            <li><a href="/tenders/2026-14">RFP 2026-14 Electronic Flight Folder solution for A320 fleet</a></li>
            <li><a href="/tenders/2026-15">Supply of catering trolleys for aircraft cabins</a></li>
            <li><a href="javascript:alert(1)">Flight planning system tender</a></li>
        </ul></body></html>"""
        portal = {"airline": "Example Air", "url": "https://air.example/tenders", "country": "Kenya", "region": "Sub-Saharan Africa"}
        outcome, items = RFPS.scan_portal(portal, self.relevance, TODAY, fetch_page=lambda _url: (page, "https://air.example/tenders"), is_public=lambda url: url.startswith("https://air.example/"))
        self.assertEqual(outcome, "ok")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://air.example/tenders/2026-14")
        self.assertEqual(self.relevance.focus(items[0]["matched_terms"]), "eff")
        self.assertEqual(items[0]["buyer"], "Example Air")
        challenge = "<title>Just a moment...</title>"
        self.assertEqual(RFPS.scan_portal(portal, self.relevance, TODAY, fetch_page=lambda _url: (challenge, portal["url"]))[0], "blocked")

        def forbidden(_url):
            raise urllib.error.HTTPError(portal["url"], 403, "Forbidden", Message(), None)

        self.assertEqual(RFPS.scan_portal(portal, self.relevance, TODAY, fetch_page=forbidden)[0], "blocked")

    def test_portal_fetch_refuses_private_addresses(self):
        for url in ("http://127.0.0.1/admin", "http://localhost/", "file:///etc/passwd", "http://169.254.169.254/latest/meta-data"):
            outcome, items = RFPS.scan_portal({"airline": "X", "url": url}, self.relevance, TODAY)
            self.assertEqual((outcome, items), ("invalid", []))

    def test_portal_list_and_summary_are_aggregate_only(self):
        path = Path(__file__).with_name("_portals_fixture.json")
        path.write_text(json.dumps([
            {"airline": "Example Air", "url": "https://a.example/rfp; https://b.example/tenders.", "country": "Kenya", "region": "Sub-Saharan Africa"},
            {"airline": "", "url": "https://ignored.example"},
            {"airline": "No URL Air", "url": "see email"},
        ]), encoding="utf-8")
        try:
            portals = RFPS.load_portals(path)
        finally:
            path.unlink()
        self.assertEqual([portal["url"] for portal in portals], ["https://a.example/rfp", "https://b.example/tenders"])
        summary = {}
        outcomes = iter([("ok", []), ("blocked", [])])
        RFPS.capture_airline_portals(CONFIG, self.relevance, date(2024, 1, 1), TODAY, portals=portals, scan=lambda *_: next(outcomes), summary=summary)
        self.assertEqual(summary, {"portals": 2, "ok": 1, "blocked": 1})
        self.assertNotIn("example", json.dumps(summary))

    def test_undated_portal_notices_age_from_first_seen(self):
        current = [{"id": "p", "status": "unknown", "published": None, "matched_terms": ["Electronic flight folder"]}]
        merged = RFPS.merge_history([{"id": "p", "first_seen": "2026-01-02T06:00:00+00:00"}], current, date(2024, 11, 25), TODAY, "2026-11-25T06:00:00+00:00")
        self.assertEqual(merged[0]["published"], "2026-01-02")


class ExportPortalTests(unittest.TestCase):
    def test_export_keeps_only_airlines_with_portals_and_maps_country(self):
        spec = importlib.util.spec_from_file_location("export_rfp_portals", Path(__file__).resolve().parents[1] / "scripts" / "export_rfp_portals.py")
        export = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(export)
        world = json.loads((Path(__file__).resolve().parents[1] / "assets" / "ne_110m_admin_0_countries.geojson").read_text(encoding="utf-8"))
        records = [
            {"fields": {"Airline": "Kenya Airways", "HQ": "Kenya", "RFP Website": "https://www.kenya-airways.com/tenders"}},
            {"fields": {"Airline": "No Portal Air", "HQ": "Kenya"}},
            {"fields": {"Airline": "Embraer", "HQ": "Brazil", "RFP Website": "https://embraer.example"}},
        ]
        rows = export.portal_rows(records, world)
        self.assertEqual(rows, [{"airline": "Kenya Airways", "url": "https://www.kenya-airways.com/tenders", "country": "Kenya", "region": "Sub-Saharan Africa"}])
        self.assertTrue(str(export.OUTPUT_PATH).endswith("data/raw/capture_rfp-portals.json"))


class ReliabilityTests(unittest.TestCase):
    def test_rate_limits_wait_for_retry_after_then_fail_without_secrets(self):
        headers = Message()
        headers["Retry-After"] = "120"
        error = urllib.error.HTTPError("https://api.sam.gov/x?api_key=secret", 429, "Too Many", headers, None)
        self.assertEqual(RFPS.retry_wait(error, 0), 120)
        calls = []
        original = RFPS.urllib.request.urlopen

        def fail(*_args, **_kwargs):
            calls.append(1)
            raise error

        RFPS.urllib.request.urlopen = fail
        waits = []
        try:
            with self.assertRaises(RuntimeError) as raised:
                RFPS.http_json("https://api.sam.gov/x?api_key=secret", retries=2, sleep=waits.append)
        finally:
            RFPS.urllib.request.urlopen = original
        self.assertEqual(len(calls), 3)
        self.assertEqual(waits, [120, 120])
        self.assertNotIn("secret", str(raised.exception))

    def test_failed_sources_are_reported_without_blocking_others(self):
        def broken(*_):
            raise RuntimeError("HTTP 503 from example")

        def working(*_):
            return [{"id": "rfp-a"}, {"id": "rfp-a"}]

        items, health = RFPS.run_sources(
            [("a", "A", broken, ""), ("b", "B", working, ""), ("c", "C", None, "C_KEY is not set")],
            CONFIG, RFPS.Relevance(CONFIG), date(2024, 1, 1), TODAY,
        )
        self.assertEqual(len(items), 2)
        self.assertEqual([(entry["status"], entry["count"]) for entry in health], [("error", 0), ("ok", 1), ("skipped", 0)])

    def test_history_keeps_awards_ages_open_notices_and_sorts_by_deadline(self):
        previous = [
            {"id": "old-open", "status": "open", "deadline": "2026-11-01", "published": "2026-10-01", "first_seen": "2026-10-01"},
            {"id": "awarded", "status": "awarded", "published": "2025-06-01", "first_seen": "2025-06-01"},
            {"id": "expired", "status": "awarded", "published": "2023-01-01"},
            {"id": "seen", "status": "open", "deadline": "2026-12-20", "published": "2026-11-01", "first_seen": "2026-11-02"},
        ]
        current = [
            {"id": "seen", "status": "open", "deadline": "2026-12-20", "published": "2026-11-01", "matched_terms": ["EFB"]},
            {"id": "soon", "status": "open", "deadline": "2026-12-01", "published": "2026-11-20", "matched_terms": ["Flight planning"]},
        ]
        merged = RFPS.merge_history(previous, current, date(2024, 11, 25), TODAY, "2026-11-25T06:00:00+00:00")
        by_id = {item["id"]: item for item in merged}
        self.assertEqual([item["id"] for item in merged], ["soon", "seen", "awarded", "old-open"])
        self.assertEqual(by_id["old-open"]["status"], "closed")
        self.assertEqual(by_id["seen"]["first_seen"], "2026-11-02")
        self.assertEqual(by_id["soon"]["first_seen"], "2026-11-25T06:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
