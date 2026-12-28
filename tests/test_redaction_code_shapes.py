"""The generic "Secret assignment" rule must not rewrite source code (replay finding).

Replaying real sessions offline (scripts/bench_replay.py) found 154 redactions in one
session, all from this rule, that broke 42 of 102 exact restores. Each KEPT row is one
of the value shapes from that replay (letters a, digits 9):

  ?9",            SQL bind parameters          (70 times)
  &aaa,           Rust reference types         (30 times)
  aaaa            receiver keywords like self
  {aaaa_aaa_aaa}  format placeholders
  aaaa::aaaaa_aaaa(aaaaa,   path calls (only from std, crate, self or a type name)

Snake_case identifiers were kept once too. They are hidden again, everywhere: a passphrase
of plain words (correct_horse_battery) looks exactly the same, and a hidden line of code
costs less than a password on disk. The same goes for lower-case a::b.

REDACTED rows are known-bad controls: real-looking credentials next to the same names
must still go. Secrets are invented and joined at runtime.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "skills", "token-optimizer", "scripts"))

import credential_patterns as cp  # noqa: E402


@pytest.fixture(autouse=True)
def _no_custom_patterns(tmp_path, monkeypatch):
    empty = tmp_path / "none.json"
    empty.write_text('{"patterns": []}', encoding="utf-8")
    monkeypatch.setenv("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", str(empty))
    monkeypatch.setattr(cp, "_CUSTOM_STATE", None)
    yield
    cp._CUSTOM_STATE = None


KEPT = {
    "sql-bind-numbered": '    "SELECT id FROM users WHERE password = ?1",',
    "sql-bind-numbered-2": '        "UPDATE s SET token = ?2 WHERE id = ?3",',
    "sql-bind-bare": "cur.execute('DELETE FROM t WHERE api_key = ?', (k,))",
    "sql-bind-dollar": '"SELECT 1 FROM users WHERE password = $1"',
    "rust-ref-str": "fn login(user: &str, password: &str, token: &str,) -> bool {",
    "rust-ref-lifetime": "    api_key: &'a str,",
    "rust-ref-mut": "fn fill(secret: &mut Vec<u8>) {}",
    "rust-ref-slice": "fn sign(key_bytes: &[u8], secret: &[u8]) {}",
    "receiver-self": "        let token = self.token;",
    "receiver-self-bare": "    password: self,",
    "receiver-this": "    const token = this.token;",
    "placeholder-unquoted": "password = {db_pass_env}",
    "placeholder-quoted": '"api_key": "{api_key_value}",',
    "placeholder-fmt-spec": "secret = {secret_val:>10}",
    "placeholder-double": "token: {{auth_tok}}",
    "path-call-crate": "    let token = crate::jwt::encode_token(claims, &key)?;",
    "path-call-std": '    let password = std::env::var("PW").unwrap();',
    "path-bare": "    secret: Secret::default(),",
    "generic-type": "    secret_key: Option<&str>,",
    "template-spaced": "  PASSWORD: ${{ secrets.DEPLOY_PW }}",
    "template-jinja": "db_password = {{ vault_db_password }}",
}

REDACTED = {
    "env-mixed": ("PASSWORD=" + "hunter2", "hunter2"),
    "lower-env": ("password=" + "hunter2", "hunter2"),
    "quoted-literal": ('"api_key": "' + "FAKEquotedLiteral99" + '"', "FAKEquotedLiteral99"),
    "bind-lookalike": ("password = ?" + "hunter2FAKE", "hunter2FAKE"),
    "dollar-lookalike": ("token = $" + "1abcFAKE9", "1abcFAKE9"),
    "self-prefix": ("secret = self" + "FAKE123x", "selfFAKE123x"),
    "snake-mixed-segment": ("secret_key = my_db_pw_" + "99999999_x9Z", "99999999_x9Z"),
    "stripe-like": ("api_key = sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc", "4eC39HqLyjWDarjtT1zdp7dc"),
    "quoted-brace-prose": ('password = "{' + "FAKE pw with braces}" + '"', "FAKE pw with braces"),
    "unbalanced-brace": ("token = {" + "FAKEabc}}", "FAKEabc"),
    "two-segment-ident": ("f(api_key=" + "api_key" + ")", "api_key)"),
    "number-pin": ("PASSWORD=" + "12345678", "12345678"),
    "lowercase-angle": ("token = abc<" + "FAKEsecret9", "FAKEsecret9"),
    "brace-no-space": ("password = {{" + "FAKEbraced1", "FAKEbraced1"),
}


@pytest.mark.parametrize("text", list(KEPT.values()), ids=list(KEPT))
def test_code_shaped_value_is_left_alone(text):
    assert cp.redact_credentials(text) == text


@pytest.mark.parametrize("text,secret", list(REDACTED.values()), ids=list(REDACTED))
def test_real_looking_value_still_redacts(text, secret):
    out = cp.redact_credentials(text)
    assert secret not in out, out
    assert "[CREDENTIAL REDACTED" in out, out


def test_restore_of_a_code_file_is_bit_for_bit():
    """A whole archived source excerpt passes through untouched (expand returns it)."""
    source = "\n".join(KEPT.values()) + "\n"
    assert cp.redact_credentials(source) == source


def test_mixed_line_redacts_only_the_secret():
    line = 'conn(password = ?1, token="' + "FAKEliteralTok77" + '", user: &str)'
    out = cp.redact_credentials(line)
    assert "FAKEliteralTok77" not in out
    assert "password = ?1" in out and "user: &str" in out


# Values shaped like code identifiers but sitting where a secret ends (end of line, no code
# delimiter after) are secrets: an unquoted passphrase, a password that starts with &.
@pytest.mark.parametrize("text,secret", [
    ("password=correct_horse_battery_staple", "correct_horse_battery_staple"),
    ("DB_SECRET=blue_sky_river\n", "blue_sky_river"),
    ("PASSWORD=&Xy9#kL2", "&Xy9#kL2"),
], ids=["snake-passphrase", "snake-passphrase-newline", "amp-password"])
def test_code_shaped_secret_at_line_end_still_redacts(text, secret):
    out = cp.redact_credentials(text)
    assert secret not in out, out
    assert "[CREDENTIAL REDACTED" in out, out


@pytest.mark.parametrize("text", [
    "token = this.make_token(x)", "token: &'a str,", "key: &mut Vec<u8>)",
])
def test_code_values_followed_by_code_delimiters_stay(text):
    assert cp.redact_credentials(text) == text


def test_indented_yaml_secret_still_redacts():
    text = "    environment:\n      DB_PASSWORD: some_secret_value\n"
    out = cp.redact_credentials(text)
    assert "some_secret_value" not in out and "[CREDENTIAL REDACTED" in out, out


# A value is code only when all of it looks like code. These start like code and are secrets.
@pytest.mark.parametrize("head,secret", [
    ("JWT_SECRET=", "super-secret-jwt-token-with-at-least-32-characters-long"),
    ("PASSWORD=", "this-is-my-secret-2026"), ("PASSWORD=", "self-hosted-Pa55"),
    ("PASSWORD=", "self.hosted.Pa55"), ("PASSWORD=", "Tr0ub4dor<3xyz"), ("PASSWORD=", "foo::bar99"),
    ("PASSWORD=", "?!Xk29abc"), ("DB_SECRET=", "correct_horse_battery;"),
    ("  DB_SECRET=", "correct_horse_battery"), ("export API_TOKEN=", "this-token-is-real-9918"),
    ("password: ", "super-secret-value-2026"), ("password = ", "Tr0ub4dor<3xyz"),
    ("  password: ", "foo::bar99"), ("user=bob password=", "correct_horse_battery"),
    ("password: ", "{abc}Kd9"), ("password: ", "{abc}-Kd9"), ("password: ", "Option<Tuna77>"),
    ("password: ", "super.secret.value"), ("PASSWORD=", "{Tuna77}"), ("password: ", "{a:Kd9}"),
    ("password: ", "&battery"), ("password = ", "?12345678"), ("password: ", "self.hosted.Pa55"),
    ("password=", "this.is.my.pw"), ("password: ", "self.correct.horse"), ("password = ", "cls.river.this"),
    ("password=", "this.is?.my.pw"), ("token = ", "this?.auth?.token"),
    ("    password = ", "correct_horse_battery"), ("    password: ", "correct_horse_battery_staple"),
    ("f(token=", "correct_horse_battery"), ("password = ", "blue::battery"), ("    pwd = ", "Blue::Battery"),
])
@pytest.mark.parametrize("tail", ["", "\n", ", next"])
def test_secret_that_starts_like_code_still_redacts(head, secret, tail):
    out = cp.redact_credentials(head + secret + tail)
    assert secret.rstrip(";") not in out and "[CREDENTIAL REDACTED" in out, out


@pytest.mark.parametrize("text", [
    "token = self.token\n", "f(token=self.token, key=this.key)", "    secret: Vec<HashMap<String, u8>>,",
    "SELECT 1 WHERE token = $1::text", "PASSWORD={{ vault_pw }}",
    "const token = this?.token;", "    secret: Option<Box<dyn Path>>,", "token: Promise<string>;",
])
def test_whole_code_values_stay(text):
    assert cp.redact_credentials(text) == text
