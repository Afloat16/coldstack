from unittest.mock import patch

import pytest

from coldmemory import cartridge_spec, hook_cmd, scope_keys
from coldmemory.ingest import parse_source
from coldmemory.ingest_policy import ReleaseDenied
from coldmemory.mcp_server import Server
from coldmemory.verifier import NO_MATCH

LEGACY = {"mosaics": []}
STRICT = {"mosaics": [], "require_classification": True}
QUESTION = "Who is the renewal contact for Birch Inc?"
CEDAR = "# Cedar Inc\n\nThe renewal contact for Cedar Inc is Fern Quartz."


@pytest.fixture
def clients(tmp_path):
    store = tmp_path / "store"
    keys = tmp_path / "keys"
    keys.mkdir()
    trust = {}
    for scope in ("birch", "cedar"):
        (tmp_path / scope).mkdir()
        key = scope_keys.generate(keys, scope)
        trust[scope] = f"{scope}={key / 'trust.pem'}"

    def publish(scope="birch", policy=STRICT):
        source = parse_source(f"obsidian:{tmp_path / scope}")
        return cartridge_spec.compile_bundle(store, scope, [source], scope,
                                             sign_key=keys / scope / "sign.pem", policy=policy)

    return store, trust, publish


def accepted(publish, *args, **kwargs):
    try:
        result = publish(*args, **kwargs)
    except ValueError as error:
        result = error
    assert isinstance(result, cartridge_spec.Bundle), result
    return result


@pytest.mark.parametrize("policy", [LEGACY, {**LEGACY, "require_classification": False}])
def test_legacy_default_accepts_unlabelled_note(tmp_path, clients, policy):
    store, _, publish = clients
    (tmp_path / "birch/Cedar.md").write_text(CEDAR)
    assert accepted(publish, policy=policy).revision == cartridge_spec.load(store, "birch").revision


def assert_denied_before_signing(tmp_path, clients, field):
    _, _, publish = clients
    (tmp_path / "birch/Cedar.md").write_text((f"---\n{field}\n---\n" if field else "") + CEDAR)
    assert_classification_denied(publish)


def assert_classification_denied(publish):
    with patch.object(scope_keys, "sign", wraps=scope_keys.sign) as sign:
        with pytest.raises(ValueError) as err:
            publish()
        sign.assert_not_called()
    assert isinstance(err.value, ReleaseDenied)
    assert "classification" in str(err.value)
    assert "Fern" not in str(err.value)


def test_missing_classification_before_signing(tmp_path, clients):
    assert_denied_before_signing(tmp_path, clients, "")


def test_mismatched_classification_before_signing(tmp_path, clients):
    assert_denied_before_signing(tmp_path, clients, "classification: cedar")


def test_duplicate_classifications_before_signing(tmp_path, clients):
    assert_denied_before_signing(tmp_path, clients, "classification: birch\nclassification: birch")


@pytest.mark.parametrize("field", [
    "classification:", "classification: [birch]",
    "classification:\n  - birch", "classification: birch\n  - birch",
    "classification: 'birch",
    "Classification: cedar\nclassification: birch", "classification: birch\n'classification': cedar",
    "classification: birch\n!!str classification: cedar", "classification: birch\n&key classification: cedar",
    "classification: birch\n{classification: cedar}", "classification: birch\nclassification cedar",
    "classification: birch\n  cedar", "classification: birch\n? classification\n: cedar",
    "classification: birch\n  classification: cedar", "classification: birch\nclassification = cedar",
])
def test_malformed_classification_before_signing(tmp_path, clients, field):
    assert_denied_before_signing(tmp_path, clients, field)


def test_matching_classification_is_signed(tmp_path, clients):
    store, _, publish = clients
    (tmp_path / "birch/Guide.md").write_text("---\nclassification: birch\n---\n# Guide")
    bundle = accepted(publish)
    assert bundle.manifest["scope_signature"]
    assert bundle.revision == cartridge_spec.load(store, "birch").revision


def test_other_metadata_is_not_a_classification(tmp_path, clients):
    _, _, publish = clients
    (tmp_path / "birch/Guide.md").write_text(
        "---\nclassification: birch\nclassification-level: 2\ntags:\n  - classification\n"
        "summary: |\n  classification guide\n---\n# Guide")
    assert accepted(publish).manifest["counts"]["notes"] == 1


@pytest.mark.parametrize("invalid", [None, 1, "false", []])
def test_policy_requires_boolean(tmp_path, clients, invalid):
    _, _, publish = clients
    (tmp_path / "birch/Cedar.md").write_text(CEDAR)
    with pytest.raises(ValueError, match="boolean"):
        publish(policy={**STRICT, "require_classification": invalid})


@pytest.fixture(params=[LEGACY, STRICT], ids=["legacy", "strict"])
def initial_policy(request):
    return request.param


def signed(tmp_path, clients, initial_policy):
    store, trust, publish = clients
    (tmp_path / "cedar/Cedar.md").write_text("---\nclassification: cedar\n---\n" + CEDAR)
    accepted(publish, "cedar", policy=initial_policy)
    (tmp_path / "birch/Contract.md").write_text(
        "---\nclassification: birch\n---\n# Birch Inc\n\nThe renewal contact for Birch Inc is Robin Vale on March 3.")
    (tmp_path / "birch/Amendment.md").write_text(
        '---\nclassification: "birch"\nsupersedes: "[[Contract]]"\n---\n# Amendment\n\n'
        "The renewal contact for Birch Inc is River Moss on April 2.")
    accepted(publish, policy=initial_policy)
    return clients


def mount(store, trust):
    return Server(store, ["birch:ro,explicit", "cedar:ro,explicit"], trust_keys=list(trust.values()))


def test_explicit_reads(tmp_path, clients, initial_policy):
    store, trust, _ = signed(tmp_path, clients, initial_policy)
    server = mount(store, trust)
    for reader in (server, server, mount(store, trust)):
        answer = reader.memory_ask(QUESTION, scope="birch")
        files = reader.memory_locate("renewal contact", scope="birch")
        assert "River Moss" in answer and "April 2" in answer and "March 3" not in answer
        assert "Amendment.md" in answer and "Amendment.md" in files
        assert "Cedar" not in answer + files and "Fern Quartz" not in answer + files
    assert "Fern Quartz" in server.memory_ask("Who is the renewal contact for Cedar Inc?", scope="cedar")
    assert server.memory_ask(QUESTION).startswith(NO_MATCH)
    assert server.memory_ask("zyxwvuts", scope="birch").startswith(NO_MATCH)
    with pytest.raises(ValueError, match="scope denied"):
        server.memory_ask(QUESTION, scope="other")


def test_single_scope_hook(tmp_path, clients, initial_policy):
    store, trust, _ = signed(tmp_path, clients, initial_policy)
    packet = hook_cmd._run_stateless_prompt(store, "birch", [trust["birch"]], False, QUESTION)
    assert "River Moss" in packet and "Fern Quartz" not in packet


@pytest.mark.parametrize("mutation", ["changed", "moved", "added"])
def test_unpublished_sources(tmp_path, clients, initial_policy, mutation):
    store, trust, publish = signed(tmp_path, clients, initial_policy)
    active = cartridge_spec.load(store, "birch").revision
    server = mount(store, trust)
    assert "River Moss" in server.memory_ask(QUESTION, scope="birch")
    cedar = tmp_path / "cedar/Cedar.md"
    if mutation == "changed":
        (tmp_path / "birch/Amendment.md").write_text(cedar.read_text())
    elif mutation == "moved":
        cedar.rename(tmp_path / "birch/Cedar.md")
    else:
        (tmp_path / "birch/Cedar.md").write_text(CEDAR)
    assert_classification_denied(publish)
    assert cartridge_spec.load(store, "birch").revision == active
    for reader in (server, mount(store, trust)):
        answer = reader.memory_ask("Who is the renewal contact for Cedar Inc?", scope="birch")
        files = reader.memory_locate("Cedar Inc", scope="birch")
        assert "Fern Quartz" not in answer + files and "Cedar.md" not in answer + files
    packet = hook_cmd._run_stateless_prompt(store, "birch", [trust["birch"]], False, QUESTION)
    assert "Fern Quartz" not in packet and "Cedar.md" not in packet


def test_changed_note_needs_new_signature(tmp_path, clients, initial_policy):
    store, trust, publish = signed(tmp_path, clients, initial_policy)
    path = tmp_path / "birch/Amendment.md"
    original = path.read_text()
    path.write_text(original.replace("classification: \"birch\"", "classification: cedar"))
    assert_classification_denied(publish)
    path.write_text(original.replace("River Moss", "Linden Ray"))
    assert "Linden Ray" not in mount(store, trust).memory_ask(QUESTION, scope="birch")
    publish()
    assert "Linden Ray" in mount(store, trust).memory_ask(QUESTION, scope="birch")
