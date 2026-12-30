import time
from urllib.parse import quote
import httpx

class ApifyError(Exception): pass
class ApifyHTTPError(ApifyError): pass
class ApifyRunError(ApifyError): pass
class ApifyTimeoutError(ApifyError): pass

class ApifyClient:
    def __init__(self, token: str, *, client=None, timeout_seconds=120, poll_interval=1):
        if not token: raise ValueError('Apify token required')
        self.client = client or httpx.Client(timeout=30, follow_redirects=False)
        self.token, self.timeout_seconds, self.poll_interval = token, timeout_seconds, poll_interval

    def _request(self, method, path, **kwargs):
        try:
            response = self.client.request(method, 'https://api.apify.com/v2/' + path, headers={'Authorization': 'Bearer ' + self.token}, **kwargs)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ApifyHTTPError('Apify request failed') from exc

    def run_actor(self, actor: str, actor_input: dict, *, max_charge_usd=None) -> list[dict]:
        normalized = actor.replace('/', '~')
        if not normalized or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_~' for c in normalized): raise ValueError('Invalid actor')
        end = time.monotonic() + self.timeout_seconds
        params = {'waitForFinish': min(60, max(1, self.timeout_seconds))}
        if max_charge_usd is not None:
            params['maxTotalChargeUsd'] = max_charge_usd
        data = self._request('POST', 'acts/' + quote(normalized, safe='~') + '/runs', params=params, json=actor_input).get('data', {})
        while data.get('status') in ('READY', 'RUNNING', 'ABORTING', 'TIMING-OUT'):
            if time.monotonic() >= end: raise ApifyTimeoutError('Apify run timed out')
            time.sleep(min(self.poll_interval, max(0, end - time.monotonic())))
            run_id = data.get('id')
            if not run_id: raise ApifyRunError('Missing run ID')
            data = self._request('GET', 'actor-runs/' + quote(run_id, safe='')).get('data', {})
        if data.get('status') != 'SUCCEEDED': raise ApifyRunError('Apify run did not succeed')
        dataset = data.get('defaultDatasetId')
        if not dataset: raise ApifyRunError('Missing dataset ID')
        items = self._request('GET', 'datasets/' + quote(dataset, safe='') + '/items', params={'clean': 'true'})
        if not isinstance(items, list): raise ApifyRunError('Invalid dataset')
        return items
