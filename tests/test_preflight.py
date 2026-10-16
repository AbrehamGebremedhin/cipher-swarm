import unittest

from cipher_swarm.preflight import run_checks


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
