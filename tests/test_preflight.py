import contextlib
import io
import unittest
from unittest.mock import patch

from cipher_swarm.preflight import main, run_checks


def fake_http(url, body=None, headers=None):
    if "ping" in url:
        return {}
    if "fundingInfo" in url:
        return [{"symbol": "XUSDT", "fundingIntervalHours": 4}, {"symbol": "YUSDT", "fundingIntervalHours": 8}]
    if "hyperliquid" in url:
        return {"universe": [{"name": "BTC"}, {"name": "ETH"}]}
    if "deepseek" in url:
        return {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]}
    if "/accounts/" in url:
        return {"balance": {"balance": 100 * 10**8}}
    raise AssertionError(url)


class TestPreflight(unittest.TestCase):
    def status(self, res):
        return {name: st for st, name, _ in res}

    def test_mock_run_skips_paid_services(self):
        s = self.status(run_checks("mock", None, http=fake_http, env={}))
        self.assertEqual(s["binance futures API"], "PASS")
        self.assertEqual(s["deepseek"], "SKIP")
        self.assertEqual(s["hedera"], "SKIP")

    def test_hyperliquid_source_skips_binance_without_requesting_it(self):
        def hl_only(url, body=None, headers=None):
            if "binance" in url:
                raise AssertionError("Binance must not be requested")
            return fake_http(url, body, headers)

        res = run_checks(http=hl_only, env={}, source="hyperliquid")
        self.assertEqual(self.status(res)["binance futures API"], "SKIP")
        self.assertEqual(self.status(res)["hyperliquid API"], "PASS")
        self.assertFalse(any(status == "FAIL" for status, _, _ in res))
        self.assertTrue(any("hyperliquid" in detail.lower() for status, name, detail in res
                            if status == "SKIP" and name == "binance futures API"))

    def test_preflight_cli_hyperliquid_succeeds_and_prints_skip(self):
        real_checks = run_checks
        output = io.StringIO()
        with patch("cipher_swarm.preflight.run_checks", side_effect=lambda *args, **kwargs:
                   real_checks(*args, **kwargs, http=fake_http, env={})), contextlib.redirect_stdout(output):
            self.assertEqual(main(["--source", "hyperliquid"]), 0)
        self.assertTrue(any(line.startswith("SKIP") and "binance futures API" in line
                            for line in output.getvalue().splitlines()))

    def test_explicit_live_source_keeps_binance_check(self):
        self.assertEqual(self.status(run_checks(http=fake_http, env={}, source="live"))["binance futures API"], "PASS")

    def test_deepseek_missing_key_and_wrong_model_fail(self):
        self.assertEqual(self.status(run_checks("deepseek", None, http=fake_http, env={}))["deepseek"], "FAIL")
        env = {"DEEPSEEK_API_KEY": "k", "SWARM_DEEPSEEK_MODEL": "deepseek-chat"}
        res = run_checks("deepseek", None, http=fake_http, env=env)
        self.assertEqual(self.status(res)["deepseek"], "FAIL")
        self.assertTrue(any("not offered" in d for _, n, d in res if n == "deepseek"))
        ok = run_checks("deepseek", None, http=fake_http, env={"DEEPSEEK_API_KEY": "k"})
        self.assertEqual(self.status(ok)["deepseek"], "PASS")

    def test_hedera_needs_credentials(self):
        self.assertEqual(self.status(run_checks("mock", "hedera:testnet", http=fake_http, env={}))["hedera"], "FAIL")

    def test_network_failure_reported_not_raised(self):
        def down(url, body=None, headers=None):
            raise OSError("unreachable")
        s = self.status(run_checks("mock", None, http=down, env={}))
        self.assertEqual(s["binance futures API"], "FAIL")
        self.assertEqual(s["hyperliquid API"], "FAIL")


if __name__ == "__main__":
    unittest.main()
