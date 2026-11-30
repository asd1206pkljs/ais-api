import hashlib

from app.services.server_keys import KEY_PREFIX, generate_api_key, hash_api_key, verify_api_key


def test_keys_are_random_and_prefixed():
    a, b = generate_api_key(), generate_api_key()
    assert a != b and a.startswith(KEY_PREFIX) and len(a) > 40


def test_hash_is_sha256_hex():
    key = "ais_srv_example"
    assert hash_api_key(key) == hashlib.sha256(key.encode()).hexdigest()
    assert len(hash_api_key(key)) == 64


def test_verify_only_accepts_the_matching_key():
    key = generate_api_key()
    digest = hash_api_key(key)
    assert verify_api_key(key, digest) is True
    assert verify_api_key(key + "x", digest) is False
    assert verify_api_key("", digest) is False
    assert verify_api_key(None, digest) is False
    assert verify_api_key(key, None) is False
    assert verify_api_key(key, "") is False
