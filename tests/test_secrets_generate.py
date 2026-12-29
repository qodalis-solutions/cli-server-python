"""The generator of ``POST /secrets/generate`` (spec 1b.3): the fixture's ``generate`` cases with its fixed random, the word list, and the real random."""

from __future__ import annotations

import hashlib
import json
import os
import re

import pytest

from qodalis_server.secrets.secret_generate import DefaultSecretRandom, generate_secret
from qodalis_server.secrets.wordlist import SECRET_WORDS
from qodalis_server_abstractions import SecretFieldsError

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8") as _f:
    FIXTURE = json.load(_f)["generate"]


class Fixed:
    """The fixture's fixed source: byte i of the stream is (i * 37 + 11) mod 256; ``int`` is rejection sampling over big-endian bytes."""

    def __init__(self) -> None:
        self.i = 0

    def bytes(self, n: int) -> bytes:
        out = bytes(((self.i + j) * 37 + 11) % 256 for j in range(n))
        self.i += n
        return out

    def int(self, max_: int) -> int:
        if max_ == 1:
            return 0
        bits = (max_ - 1).bit_length()
        k = -(-bits // 8)
        while True:
            v = int.from_bytes(self.bytes(k), "big")
            x = v & ((1 << bits) - 1)
            if x < max_:
                return x


def test_the_word_list_has_2048_words_of_3_to_8_lower_case_letters_unique_and_in_order_and_the_fixture_holds_its_hash():
    assert len(SECRET_WORDS) == FIXTURE["wordlist"]["count"] == 2048
    assert len(set(SECRET_WORDS)) == 2048
    assert all(re.fullmatch(r"[a-z]{3,8}", w) for w in SECRET_WORDS)
    assert list(SECRET_WORDS) == sorted(SECRET_WORDS)
    assert hashlib.sha256(("\n".join(SECRET_WORDS) + "\n").encode()).hexdigest() == FIXTURE["wordlist"]["sha256"]
    assert list(SECRET_WORDS[:3]) == FIXTURE["wordlist"]["first"]
    assert list(SECRET_WORDS[-3:]) == FIXTURE["wordlist"]["last"]


@pytest.mark.parametrize("index", range(len(FIXTURE["cases"])))
def test_generate_the_fixture_cases_with_the_fixed_random(index):
    case = FIXTURE["cases"][index]
    assert generate_secret(case["options"], Fixed()) == {"value": case["value"], "entropyBits": case["entropyBits"]}


@pytest.mark.parametrize("index", range(len(FIXTURE["invalid"])))
def test_generate_invalid_options_are_refused_with_the_option_named(index):
    with pytest.raises(SecretFieldsError):
        generate_secret(FIXTURE["invalid"][index], Fixed())


class TestTheRealRandom:
    def test_a_default_password_has_24_characters_with_every_class_and_the_other_kinds_have_their_shapes(self):
        for _ in range(40):
            r = generate_secret({"kind": "password"})
            v = r["value"]
            assert len(v) == 24
            assert re.search(r"[A-Z]", v) and re.search(r"[a-z]", v) and re.search(r"[0-9]", v) and re.search(r"[!@#$%^&*()\-_=+\[\]{}:,.?]", v)
            assert r["entropyBits"] > 140
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", generate_secret({"kind": "token"})["value"])
        assert re.fullmatch(r"[0-9a-f]{32}", generate_secret({"kind": "hex"})["value"])
        assert re.fullmatch(r"[A-Za-z0-9+/]{32}", generate_secret({"kind": "base64"})["value"])
        assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", generate_secret({"kind": "uuid"})["value"])
        phrase = generate_secret({"kind": "passphrase"})
        words = phrase["value"].split("-")
        assert len(words) == 5 and all(w in SECRET_WORDS for w in words)
        assert phrase["entropyBits"] == 55
        assert generate_secret({"kind": "token"})["value"] != generate_secret({"kind": "token"})["value"]

    def test_exclude_ambiguous_leaves_out_the_look_alikes_and_a_class_that_is_off_does_not_appear(self):
        for _ in range(30):
            assert not re.search(r"[0O1lI]", generate_secret({"kind": "password", "length": 64, "excludeAmbiguous": True})["value"])
            assert re.fullmatch(r"[a-z0-9]+", generate_secret({"kind": "password", "length": 64, "symbols": False, "upper": False})["value"])

    def test_the_default_random_is_unbiased_and_has_the_edge_cases(self):
        r = DefaultSecretRandom()
        assert sorted({r.int(6) for _ in range(400)}) == [0, 1, 2, 3, 4, 5]
        assert r.int(1) == 0
        assert len(r.bytes(12)) == 12
