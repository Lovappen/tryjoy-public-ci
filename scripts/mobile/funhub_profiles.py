"""Reissue two pinned development device lists as Ad Hoc profiles."""
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

API = 'https://api.appstoreconnect.apple.com/v1/'
PINS = json.loads(Path(__file__).with_name('funhub-pins.json').read_text())


def check(ok):
    if not ok:
        raise ValueError('pin or eligibility mismatch')


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=')


def token():
    config = json.loads(base64.b64decode(os.environ.pop('APP_STORE_CN_JSON_B64')))
    pem = config['key'].replace('\\n', '\n').encode()
    if config.get('is_key_content_base64') or not pem.startswith(b'-----'):
        pem = base64.b64decode(pem)
    key = serialization.load_pem_private_key(pem, None)
    now = int(time.time())
    header = dict(alg='ES256', kid=config['key_id'], typ='JWT')
    payload = dict(iss=config['issuer_id'], iat=now-20, exp=now+600, aud='appstoreconnect-v1')
    body = b'.'.join(b64url(json.dumps(x).encode()) for x in (header, payload))
    r, s = utils.decode_dss_signature(key.sign(body, ec.ECDSA(hashes.SHA256())))
    return (body + b'.' + b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))).decode()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError('unexpected redirect')


def request(url, auth, body=None):
    check(url.startswith(API))
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(),
                                 {'Authorization': 'Bearer '+auth, 'Content-Type': 'application/json'})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=40) as res:
        return json.load(res)


def rows(auth, path, **filters):
    url = API + path + '?' + urllib.parse.urlencode(dict(limit=200, **filters))
    while url:
        page = request(url, auth)
        yield from page['data']
        url = page.get('links', {}).get('next')


def reference(row):
    return {'type': row['type'], 'id': row['id']}


def devices(auth, profile, pin):
    entries = list(rows(auth, 'profiles/'+profile['id']+'/devices'))
    check(entries and all(x['attributes']['status'] == 'ENABLED' for x in entries))
    check(digest('\n'.join(sorted(x['attributes']['udid'] for x in entries))) == pin['devices'])
    return [reference(x) for x in entries]


def plan(auth, pin, profiles, cert):
    source, = [x for x in profiles if digest(x['attributes']['uuid'].upper()) == pin['uuid']]
    check(source['attributes']['profileType'] == 'IOS_APP_DEVELOPMENT')
    bundle = request(API+'profiles/'+source['id']+'/bundleId', auth)['data']
    check(digest(bundle['attributes']['identifier']) == pin['bundle'])
    attrs = dict(name='Beta AdHoc ' + pin['uuid'][:16] + '-' + PINS['certificate'][:8],
                 profileType='IOS_APP_ADHOC')
    rel = dict(bundleId=dict(data=reference(bundle)), devices=dict(data=devices(auth, source, pin)),
               certificates=dict(data=[reference(cert)]))
    return dict(type='profiles', attributes=attrs, relationships=rel)


def issue(auth, pin, profiles, data):
    existing = [x for x in profiles if x['attributes']['name'] == data['attributes']['name']]
    if existing:
        profile, = existing
    else:
        profile = request(API+'profiles', auth, {'data': data})['data']
    attrs = profile['attributes']
    check(attrs['profileType'] == 'IOS_APP_ADHOC' and attrs['profileState'] == 'ACTIVE')
    path = 'profiles/'+profile['id']
    check(reference(request(API+path+'/bundleId', auth)['data']) == data['relationships']['bundleId']['data'])
    check([reference(x) for x in rows(auth, path+'/certificates')] == data['relationships']['certificates']['data'])
    devices(auth, profile, pin)
    return request(API+path, auth)['data']['attributes']['profileContent']


def seal(contents):
    recipient = serialization.load_der_public_key(base64.b64decode(PINS['recipient']))
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    wrap = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    return recipient.encrypt(key, wrap) + nonce + AESGCM(key).encrypt(nonce, json.dumps(contents).encode(), None)


def main():
    auth = token()
    print('Checking pinned distribution certificate', flush=True)
    cert, = [x for x in rows(auth, 'certificates')
             if x['attributes'].get('certificateContent') and
             hashlib.sha256(base64.b64decode(x['attributes']['certificateContent'])).hexdigest() == PINS['certificate']]
    print('Checking original bundle and device sets', flush=True)
    profiles = list(rows(auth, 'profiles'))
    plans = [plan(auth, p, profiles, cert) for p in PINS['sources']]
    check(len(plans) == 2)
    print('Preparing Ad Hoc profiles', flush=True)
    contents = [issue(auth, p, profiles, d) for p, d in zip(PINS['sources'], plans)]
    Path(os.environ['RUNNER_TEMP'], 'profiles.enc').write_bytes(seal(contents))


if __name__ == '__main__':
    try:
        main()
    except urllib.error.HTTPError as exc:
        raise SystemExit('Apple API HTTP '+str(exc.code)) from None
    except Exception as exc:
        raise SystemExit('Profile preparation stopped: '+type(exc).__name__) from None
