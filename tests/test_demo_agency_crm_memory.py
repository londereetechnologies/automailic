"""Demo travel agency: the Client & Vendor Desk (CRM) and segmented Agency Memory MCP servers.

These are mocks of the Castle & Compass Travel tool stack under demo/travel_agency/ — the
customer's tools, not automailic features. Tool functions are called in-process (FastMCP's
decorator returns the plain function); one real stdio round-trip per server proves they
work as MCP servers with the right annotations.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("mcp")

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "demo" / "travel_agency"
SERVERS = DEMO_ROOT / "servers"
if str(DEMO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEMO_ROOT))

from agency_tools import crm_data, memory_data  # noqa: E402


def _load_server(name: str) -> ModuleType:
    module_name = f"_demo_agency_{name}_server"
    if module_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(module_name, SERVERS / f"{name}.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return sys.modules[module_name]


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "agency-state"
    monkeypatch.setenv("AGENCY_STATE_DIR", str(path))  # state resolution is lazy: read on every call
    return path


@pytest.fixture
def crm(state_dir: Path) -> ModuleType:
    return _load_server("crm")


@pytest.fixture
def memory(state_dir: Path) -> ModuleType:
    return _load_server("memory")


# ------------------------------------------------------------------------ CRM


def test_find_client_by_email_name_phone_traveler_and_refs(crm: ModuleType) -> None:
    for query in (
        "maria.garcia@example.net",
        "Maria Garcia <maria.garcia@example.net>",
        "garcia",
        "the Garcias",
        "(404) 555-0199",
        "0199",
        "Luis Garcia",
        "Rosa Hernandez",
        "CC-2025-0087",
        "cl-1042",
    ):
        matches = crm.find_client(query)["matches"]
        assert [m["client_id"] for m in matches] == ["CL-1042"], query

    top = crm.find_client("maria.garcia@example.net")["matches"][0]
    assert top["advisor"] == "Priya Shah" and top["status"] == "past_client"
    assert "Coronado Springs" in top["last_trip"] and "$6,480" in top["last_trip"]
    assert crm.find_client("Rosa Hernandez")["matches"][0]["matched_on"] == ["traveler name"]
    assert crm.find_client("david.chen@example.org")["matches"][0]["vip"] is True
    assert crm.find_client("grace.okafor@example.com")["matches"][0]["client_id"] == "CL-1095"

    # The demo's new inquiries are genuinely unknown.
    for stranger in ("jane.smith@example.com", "Jane Smith", "jordan.lee@example.com", "Jordan Lee",
                     "emily.carter@example.com", "Emily Carter"):
        result = crm.find_client(stranger)
        assert result["matches"] == [] and "create_lead" in result["hint"], stranger


def test_get_client_ages_on_trip_date_and_separates_internal_notes(crm: ModuleType) -> None:
    client = crm.get_client("CL-1042", as_of_date="2027-10-15")
    ages = {t["name"]: t["age"] for t in client["travelers"]}
    assert ages == {"Maria Garcia": 42, "Luis Garcia": 44, "Sofia Garcia": 11, "Mateo Garcia": 7}
    sofia = next(t for t in client["travelers"] if t["name"] == "Sofia Garcia")
    assert sofia["ticket_category"].startswith("adult")  # 10+ pays the adult ticket price
    assert client["pricing_party"]["adults"] == 2 and client["pricing_party"]["child_ages"] == [11, 7]
    assert client["occasional_travelers"][0]["name"] == "Rosa Hernandez"
    assert client["home_airport"]["code"] == "ATL" and "drive" in client["home_airport"]["note"]
    assert client["advisor"]["name"] == "Priya Shah" and "priya@castleandcompass.example" in client["advisor"]["signature"]
    assert any("peanut" in p.lower() for p in client["preferences"])
    assert any("ECV" in p for p in client["preferences"])
    assert client["trip_history"][0]["quote_ref"] == "CC-2025-0087"

    internal = client["internal_notes"]
    assert internal["label"] == "INTERNAL — never share with the client"
    assert any("9 days late" in n["note"] for n in internal["notes"])
    public = json.dumps({k: v for k, v in client.items() if k != "internal_notes"}).lower()
    for secret in ("9 days late", "price-sensitive", "payment plans"):
        assert secret not in public

    # Birthday boundary, and the lookup accepts an exact contact email too.
    maria = lambda on: next(t["age"] for t in crm.get_client("maria.garcia@example.net", on)["travelers"])  # noqa: E731
    assert (maria("2027-09-13"), maria("2027-09-14")) == (41, 42)
    chen = crm.get_client("CL-1017", as_of_date="2027-10-15")
    assert chen["vip"] is True and chen["referrals"] == [{"client_id": "CL-1095", "name": "Okafor family"}]
    assert any("$100 dining credit" in n["note"] for n in chen["internal_notes"]["notes"])
    okafor = crm.get_client("CL-1095")
    assert okafor["referred_by"]["client_id"] == "CL-1017" and okafor["pricing_party"]["missing_birthdates"] == ["Grace Okafor"]
    with pytest.raises(ValueError, match="find_client"):
        crm.get_client("CL-9999")


def test_create_lead_quote_refs_activity_and_persistence(crm: ModuleType, state_dir: Path) -> None:
    lead = crm.create_lead(
        "Jane Smith", "jane.smith@example.com", "First Disney trip, fall 2027",
        party_description="2 adults + 2 kids (6 and 9)", travel_window="October 2027",
    )
    assert lead["created"] is True
    client_id = lead["client"]["client_id"]
    assert client_id == "CL-1096" and lead["client"]["status"] == "lead" and lead["client"]["advisor"] == "Sam Okoro"
    again = crm.create_lead("Jane Smith", "Jane.Smith@example.com", "Duplicate email")
    assert again["created"] is False and again["client"]["client_id"] == client_id
    assert crm.find_client("jane.smith@example.com")["matches"][0]["client_id"] == client_id

    referred = crm.create_lead("Jordan Lee", "jordan.lee@example.com", "Friend of the Chens", referred_by="CL-1017")
    assert referred["client"]["advisor"] == "Alex Rivera"  # referrals follow the referrer's advisor
    assert crm.get_client(referred["client"]["client_id"])["referred_by"]["client_id"] == "CL-1017"

    first = crm.allocate_quote_ref(client_id)
    second = crm.allocate_quote_ref(client_id)
    assert first["quote_ref"] == "CC-2027-0048" and second["quote_ref"] == "CC-2027-0049"
    assert first["advisor"] == "Sam Okoro" and first["status"] == "draft"

    sent = crm.log_activity(client_id, "quote_sent", "Sent three options", quote_ref=second["quote_ref"], amount=5890)
    assert sent["quote"]["status"] == "sent" and sent["quote"]["amount"] == 5890.0
    record = crm.get_client(client_id)
    assert {q["quote_ref"] for q in record["open_quotes"]} == {"CC-2027-0048", "CC-2027-0049"}
    assert record["recent_activity"][0]["kind"] == "quote_sent"
    assert record["inquiry"]["travel_window"] == "October 2027"
    with pytest.raises(ValueError, match="belongs to CL-1042"):
        crm.log_activity(client_id, "note", "Wrong client", quote_ref="CC-2025-0087")

    booked = crm.log_activity(client_id, "booking", "Booked option B", quote_ref="CC-2027-0049", amount=5890)
    assert booked["client_status"] == "booked" and booked["quote"]["status"] == "booked"

    saved = json.loads((state_dir / "crm" / "crm.json").read_text(encoding="utf-8"))
    assert saved["quote_sequence"]["2027"] == 49
    assert any(c["client_id"] == client_id and c["status"] == "booked" for c in saved["clients"])

    crm_data.reset_state()
    assert crm.find_client("jane.smith@example.com")["matches"] == []
    assert crm.allocate_quote_ref("CL-1042")["quote_ref"] == "CC-2027-0048"


def test_vendor_economics_only_in_internal_block(crm: ModuleType) -> None:
    vendors = crm.list_vendors()["vendors"]
    assert {v["vendor_id"] for v in vendors} == {"V-WDTC", "V-DCL", "V-AIR", "V-INS", "V-XFER"}
    for vendor in vendors:
        public = json.dumps({k: v for k, v in vendor.items() if k != "internal"}).lower()
        assert "commission" not in public and "ticketing_fee" not in public, vendor["vendor_id"]
        assert vendor["internal"]["label"].startswith("INTERNAL")
        assert re.fullmatch(r"https://[a-z0-9.-]+\.example", vendor["booking_portal"])
        assert vendor["support"]["email"].endswith(".example")
    air = crm.get_vendor("V-AIR")
    assert air["internal"]["ticketing_fee_per_ticket"] == 25.0 and "Net fares" in air["internal"]["fare_type"]
    assert crm.get_vendor("V-WDTC")["internal"]["commission_percent"] == 10.0
    assert crm.get_vendor("v-ins")["internal"]["commission_percent"] == 25.0
    assert "$200 per package" in crm.get_vendor("V-WDTC")["policies"]["deposit"]
    assert "$165 each way" in crm.get_vendor("V-XFER")["policies"]["price"]
    assert [v["vendor_id"] for v in crm.list_vendors(category="insurance")["vendors"]] == ["V-INS"]
    with pytest.raises(ValueError, match="unknown vendor"):
        crm.get_vendor("V-NOPE")

    staff = {s["name"]: s for s in crm.list_staff()["staff"]}
    assert set(staff) == {"Alex Rivera", "Priya Shah", "Sam Okoro"}
    assert staff["Priya Shah"]["email"] == "priya@castleandcompass.example"
    assert [c["client_id"] for c in staff["Priya Shah"]["assigned_clients"]] == ["CL-1042"]


# --------------------------------------------------------------------- memory


def _internal_texts() -> list[str]:
    return [
        obs["text"]
        for entity in memory_data.ENTITIES
        for obs in entity["observations"]
        if obs["visibility"] == memory_data.INTERNAL or entity["sphere"] == memory_data.INTERNAL_SPHERE
    ]


def _assert_client_safe(result: dict[str, Any], internal_texts: list[str], internal_names: set[str]) -> None:
    dumped = json.dumps({k: v for k, v in result.items() if k != "query"})  # the echoed query is the caller's own text
    for text in internal_texts:
        assert json.dumps(text)[1:-1] not in dumped, text
    for entity in result.get("results", []) + result.get("entities", []):
        assert entity["sphere"] == "external" and entity["name"] not in internal_names
        assert "internal_observations" not in entity
    relations = result.get("relations", []) + [r for e in result.get("results", []) for r in e["relations"]]
    for rel in relations:
        assert rel["from"] not in internal_names and rel["to"] not in internal_names


def test_recall_client_facing_hides_internal_context_but_counts_it(memory: ModuleType) -> None:
    garcia = memory.recall("Garcia family")
    assert [r["name"] for r in garcia["results"]] == ["Garcia family"]
    observations = " ".join(garcia["results"][0]["observations"])
    for fact in ("Coronado Springs", "Star Wars", "peanut allergy", "ECV"):
        assert fact in observations
    assert "late" not in observations and "Price-sensitive" not in observations
    assert garcia["results"][0]["withheld_observations"] == 2
    assert garcia["withheld"] == {"entities": 0, "observations": 2, "relations": 1}  # 2 notes + advised_by Priya Shah
    assert {"from": "Garcia family", "relation": "loved", "to": "Disney's Coronado Springs Resort"} in garcia["results"][0]["relations"]
    assert "audience='internal'" in garcia["guidance"]

    # Matching only internal text never surfaces the entity — just a count.
    late = memory.recall("late payment")
    assert "Garcia family" not in [r["name"] for r in late["results"]]
    assert late["withheld"]["observations"] >= 1
    for internal_only in ("Priya Shah", "style guide", "out of office"):
        result = memory.recall(internal_only)
        assert result["results"] == [] and result["withheld"]["entities"] >= 1, internal_only
    assert memory.recall("Priya Shah", sphere="internal")["results"] == []
    protection = memory.recall("travel protection")  # vendor facts show; the internal style-guide rule is only counted
    assert [r["name"] for r in protection["results"]] == ["Harbor Travel Protection"]
    assert protection["withheld"]["entities"] == 1

    opened = memory.open_entities(["Garcia family", "Priya Shah", "Nobody"])
    assert [e["name"] for e in opened["entities"]] == ["Garcia family"]
    assert opened["not_found"] == ["Nobody"]
    assert opened["withheld"] == {"entities": 1, "observations": 2, "relations": 1}
    assert all("Priya Shah" not in (rel["from"], rel["to"]) for rel in opened["relations"])
    unknown = memory.recall("Jane Smith")
    assert unknown["results"] == [] and unknown["withheld"] == {"entities": 0, "observations": 0, "relations": 0}
    assert "No memories match" in unknown["guidance"]


def test_client_facing_audience_never_leaks_for_any_query(memory: ModuleType) -> None:
    internal_texts = _internal_texts()
    internal_names = {e["name"] for e in memory_data.ENTITIES if e["sphere"] == memory_data.INTERNAL_SPHERE}
    vocabulary = set()
    for entity in memory_data.ENTITIES:
        for text in [entity["name"], entity["entity_type"], *(obs["text"] for obs in entity["observations"])]:
            vocabulary.update(re.findall(r"[A-Za-z0-9']+", text))
    queries = sorted(vocabulary) + internal_texts + sorted(internal_names)
    for query in queries:
        _assert_client_safe(memory.recall(query, limit=50), internal_texts, internal_names)
    every_name = [entity["name"] for entity in memory_data.ENTITIES]
    _assert_client_safe(memory.open_entities(every_name), internal_texts, internal_names)


def test_internal_audience_returns_everything(memory: ModuleType) -> None:
    guide = memory.recall("quote style guide", audience="internal")
    assert guide["results"][0]["name"] == "Quote style guide"
    rules = " ".join(guide["results"][0]["internal_observations"])
    assert "2–3 options" in rules and "travel protection" in rules and "assigned advisor" in rules
    priya = memory.open_entities(["priya shah"], audience="internal")
    assert "Oct 12–16, 2027" in " ".join(priya["entities"][0]["internal_observations"])
    garcia = memory.recall("Garcia family", audience="internal")["results"][0]
    assert any("45 days" in text for text in garcia["internal_observations"])
    assert {"from": "Garcia family", "relation": "advised_by", "to": "Priya Shah"} in garcia["relations"]
    chen = memory.open_entities(["Chen family"], audience="internal")
    assert {"from": "Chen family", "relation": "referred", "to": "Okafor family"} in chen["relations"]
    assert any("$100 dining credit" in text for text in chen["entities"][0]["internal_observations"])
    assert "INTERNAL" in chen["guidance"]


def test_remember_relate_forget_persist(memory: ModuleType, state_dir: Path) -> None:
    created = memory.remember(
        "Jane Smith", ["Asked about a first Disney trip in fall 2027."], "client_facing", entity_type="client", sphere="external"
    )
    assert created["created"] is True and created["sphere"] == "external"
    memory.remember("Jane Smith", ["Mentioned a tight budget — lead with value."], "internal")
    duplicate = memory.remember("jane smith", ["Asked about a first Disney trip in fall 2027."], "client_facing")
    assert duplicate["added"] == [] and duplicate["already_known"][0]["visibility"] == "client_facing"

    inferred = memory.remember("Harbor claims desk", ["Slow to answer on Fridays."], "internal")
    assert inferred["sphere"] == "internal" and inferred["notes"]  # fail-closed default for internal-only memories
    leaky = memory.remember("Anika Patel", ["She is a VIP now."], "client_facing")
    assert leaky["warnings"]  # client-facing text that reads internal gets flagged

    relation = memory.relate("Jane Smith", "Advised by", "Sam Okoro")
    assert relation["relation"] == {"from": "Jane Smith", "relation": "advised_by", "to": "Sam Okoro"}
    assert relation["created"] is True and relation["visibility"] == "internal"
    assert memory.relate("jane smith", "advised_by", "sam okoro")["created"] is False
    with pytest.raises(ValueError, match="remember"):
        memory.relate("Jane Smith", "loved", "Nonexistent Resort")

    client_view = memory.recall("Jane Smith")["results"][0]
    assert client_view["observations"] == ["Asked about a first Disney trip in fall 2027."]
    assert client_view["withheld_observations"] == 1 and client_view["relations"] == []

    saved = json.loads((state_dir / "memory" / "memory.json").read_text(encoding="utf-8"))
    jane = next(e for e in saved["entities"] if e["name"] == "Jane Smith")
    assert [o["visibility"] for o in jane["observations"]] == ["client_facing", "internal"]
    assert {"from": "Jane Smith", "relation": "advised_by", "to": "Sam Okoro"} in saved["relations"]

    forgotten = memory.forget("Jane Smith", "tight budget")
    assert forgotten["forgot"] == "Mentioned a tight budget — lead with value." and forgotten["visibility"] == "internal"
    assert memory.recall("Jane Smith")["results"][0]["withheld_observations"] == 0
    with pytest.raises(ValueError, match="no observation"):
        memory.forget("Jane Smith", "tight budget")
    with pytest.raises(ValueError, match="unknown entity"):
        memory.forget("Nobody", "anything")

    memory_data.reset_state()
    assert memory.recall("Jane Smith")["results"] == []


@pytest.mark.parametrize(
    "text",
    [
        "Card 4111 1111 1111 1111 exp 12/29",
        "Paid with 4242424242424242",
        "Amex 3782 822463 10005",
        "CVV 123",
        "Passport number 123456789",
        "Her passport is C03005988",
        "SSN 123-45-6789",
    ],
)
def test_remember_refuses_card_and_passport_numbers(memory: ModuleType, state_dir: Path, text: str) -> None:
    with pytest.raises(ValueError, match="Refused") as refusal:
        memory.remember("Garcia family", [text], "internal")
    assert "Nothing was saved" in str(refusal.value)
    garcia = memory.open_entities(["Garcia family"], audience="internal")["entities"][0]
    assert text not in garcia["observations"] + garcia["internal_observations"]


def test_remember_allows_safe_lookalikes(memory: ModuleType) -> None:
    safe = [
        "Visa on file ending 1111",
        "Call (404) 555-0199 after 5pm",
        "Passport expires 2031-03-01",
        "Confirmation 12345678 for Oct 12-16 2027",
        "Passport details collected for the cruise",
    ]
    assert memory.remember("Garcia family", safe, "internal")["added"] == safe


# ---------------------------------------------------------------- stdio MCP


def _python() -> str:
    venv_python = REPO_ROOT / ".venv" / "bin" / "python"
    return str(venv_python) if venv_python.exists() else sys.executable


async def _stdio_round_trip(server: str, state_dir: Path, errlog: Any, tool: str, arguments: dict[str, Any]):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=_python(), args=[str(SERVERS / f"{server}.py")], env={"AGENCY_STATE_DIR": str(state_dir)}
    )
    async with stdio_client(params, errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            result = await session.call_tool(tool, arguments)
    return init, tools, result


def _run_round_trip(server: str, state_dir: Path, log_path: Path, tool: str, arguments: dict[str, Any]):
    with log_path.open("w", encoding="utf-8") as errlog:
        return asyncio.run(asyncio.wait_for(_stdio_round_trip(server, state_dir, errlog, tool, arguments), timeout=30))


def test_crm_stdio_round_trip(state_dir: Path, tmp_path: Path) -> None:
    init, tools, result = _run_round_trip(
        "crm", state_dir, tmp_path / "crm.stderr", "find_client", {"query": "maria.garcia@example.net"}
    )
    assert init.serverInfo.name == "crm" and "internal" in (init.instructions or "")
    lookups = {"find_client", "get_client", "list_vendors", "get_vendor", "list_staff"}
    changes = {"create_lead", "allocate_quote_ref", "log_activity"}
    assert set(tools) == lookups | changes
    for name in lookups:
        assert tools[name].annotations.readOnlyHint is True, name
    for name in changes:
        assert tools[name].annotations.readOnlyHint is False, name
    assert not result.isError
    assert result.structuredContent["matches"][0]["client_id"] == "CL-1042"
    assert (state_dir / "crm" / "crm.json").exists()  # the subprocess honoured AGENCY_STATE_DIR


def test_memory_stdio_round_trip(state_dir: Path, tmp_path: Path) -> None:
    init, tools, result = _run_round_trip(
        "memory", state_dir, tmp_path / "memory.stderr", "recall", {"query": "Garcia family"}
    )
    assert init.serverInfo.name == "memory"
    assert "client_facing" in (init.instructions or "") and "internal" in (init.instructions or "")
    assert set(tools) == {"recall", "open_entities", "remember", "relate", "forget"}
    for name in ("recall", "open_entities"):
        assert tools[name].annotations.readOnlyHint is True, name
    for name in ("remember", "relate", "forget"):
        assert tools[name].annotations.readOnlyHint is False, name
    assert tools["forget"].annotations.destructiveHint is True
    assert tools["remember"].annotations.destructiveHint is False
    assert not result.isError
    content = result.structuredContent
    assert [r["name"] for r in content["results"]] == ["Garcia family"]
    assert content["withheld"]["observations"] == 2
    assert (state_dir / "memory" / "memory.json").exists()
