#!/usr/bin/env python3
"""
A small client for S3-compatible object storage (Linode Object Storage, AWS S3, ...), with no extra packages: signed
PUT, GET, DELETE and listing (AWS Signature Version 4, path-style URLs).

MSCLO keeps its loop of past pictures here (cloud3d.py), so a restart doesn't lose them. Configure it with
environment variables, which the systemd unit reads from /etc/adsb-forecaster.env (mode 600):

  MSCLO_S3_ENDPOINT    https://us-east-1.linodeobjects.com     (your bucket's region endpoint)
  MSCLO_S3_BUCKET      msclo-loop
  MSCLO_S3_ACCESS_KEY  ...
  MSCLO_S3_SECRET_KEY  ...
  MSCLO_S3_REGION      optional; by default the first part of the endpoint's name (us-east-1)

Without them, the loop lives only in memory.
"""
from __future__ import annotations
import base64, hashlib, hmac, os, re, urllib.parse, urllib.request
from datetime import datetime, timezone
from xml.etree import ElementTree

USER_AGENT = "arkturis-forecaster/1"


class Store:
    def __init__(self, endpoint, bucket, access_key, secret_key, region=None, timeout=30):
        u = urllib.parse.urlsplit(endpoint if "://" in endpoint else "https://" + endpoint)
        if u.scheme != "https":
            raise ValueError("the object storage endpoint must use https")
        self.host, self.bucket, self.timeout = u.netloc, bucket, timeout
        self.region = region or u.netloc.split(".")[0]
        self._ak, self._sk = access_key, secret_key

    @classmethod
    def from_env(cls, env=os.environ):
        """A Store from MSCLO_S3_* variables, or None if they aren't all set."""
        need = ["MSCLO_S3_ENDPOINT", "MSCLO_S3_BUCKET", "MSCLO_S3_ACCESS_KEY", "MSCLO_S3_SECRET_KEY"]
        if not all(env.get(k) for k in need):
            return None
        return cls(*(env[k] for k in need), region=env.get("MSCLO_S3_REGION") or None)

    def _sign(self, method, path, query, payload_hash, now, extra=None):
        amz = now.strftime("%Y%m%dT%H%M%SZ")
        day = amz[:8]
        headers = {"host": self.host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz, **(extra or {})}
        names = ";".join(sorted(headers))
        canonical = "\n".join([method, path, query, "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), names, payload_hash])
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        k = ("AWS4" + self._sk).encode()
        for part in (day, self.region, "s3", "aws4_request"):
            k = hmac.new(k, part.encode(), hashlib.sha256).digest()
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers["Authorization"] = f"AWS4-HMAC-SHA256 Credential={self._ak}/{scope}, SignedHeaders={names}, Signature={sig}"
        return headers

    def _request(self, method, key="", params=None, body=b"", content_type=None, now=None, signed=None, unsigned=None):
        """signed: x-amz-* headers, which must be signed; unsigned: other headers, such as Cache-Control."""
        path = "/" + urllib.parse.quote(self.bucket) + ("/" + urllib.parse.quote(key, safe="/~") if key else "")
        query = "&".join(f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(str(v), safe='~')}" if v != "" else urllib.parse.quote(k, safe='~') + "="
                         for k, v in sorted((params or {}).items()))
        headers = self._sign(method, path, query, hashlib.sha256(body).hexdigest(), now or datetime.now(timezone.utc), signed)
        headers["User-Agent"] = USER_AGENT
        headers.update(unsigned or {})
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(f"https://{self.host}{path}" + (f"?{query}" if query else ""), data=body if method == "PUT" else None,
                                     method=method, headers={k: v for k, v in headers.items() if k != "host"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.read()

    def put(self, key, data, content_type="application/octet-stream", public=False, cache_control=None, content_encoding=None):
        """public: anyone can read it at public_url(key). content_encoding "gzip" for data stored gzipped, which browsers
        then unpack themselves."""
        unsigned = {k: v for k, v in (("Cache-Control", cache_control), ("Content-Encoding", content_encoding)) if v}
        self._request("PUT", key, body=data, content_type=content_type, signed={"x-amz-acl": "public-read"} if public else None, unsigned=unsigned)

    def public_url(self, key=""):
        """Where anyone can read a public object: the bucket's own name on the endpoint (https://bucket.us-east-1.linodeobjects.com/key)."""
        return f"https://{self.bucket}.{self.host}/{key}"

    def allow_browsers(self, origins=("*",)):
        """Lets web pages on other sites read the bucket's public objects (CORS: GET and HEAD only)."""
        rules = "".join(f"<AllowedOrigin>{o}</AllowedOrigin>" for o in origins)
        body = (f'<CORSConfiguration><CORSRule>{rules}<AllowedMethod>GET</AllowedMethod><AllowedMethod>HEAD</AllowedMethod>'
                f'<AllowedHeader>*</AllowedHeader><MaxAgeSeconds>86400</MaxAgeSeconds></CORSRule></CORSConfiguration>').encode()
        md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
        self._request("PUT", params={"cors": ""}, body=body, content_type="application/xml", unsigned={"Content-MD5": md5})

    def get(self, key):
        return self._request("GET", key)

    def delete(self, key):
        self._request("DELETE", key)

    def list(self, prefix=""):
        """Every key under a prefix."""
        keys, token = [], None
        while True:
            params = {"list-type": "2", "prefix": prefix}
            if token:
                params["continuation-token"] = token
            root = ElementTree.fromstring(self._request("GET", params=params))
            ns = re.match(r"\{[^}]*\}", root.tag)
            ns = ns.group(0) if ns else ""
            keys += [e.text for e in root.iter(f"{ns}Key")]
            nxt = root.find(f"{ns}NextContinuationToken")
            if nxt is None or not nxt.text:
                return keys
            token = nxt.text
