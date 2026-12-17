import hashlib
import hmac


def signed(key, stamp, body, signature, now):
    if len(key) < 32 or not stamp.isascii() or not stamp.isdigit() or len(stamp) != 10:
        return False
    digest = hmac.new(key.encode(), stamp.encode()+b":"+body, hashlib.sha256).hexdigest()
    return abs(now-int(stamp)) <= 300 and hmac.compare_digest(digest.encode(), signature.encode())


def compare(expected, links, actual):
    verified = {links[i] for i in expected if i in links}
    return dict(missing=sorted(verified-actual), extra=sorted(actual-verified),
                unlinked=sorted(expected-links.keys()))


def current(plan, digest):
    return plan and plan.status == "scheduled" and plan.plan_status == "final" and plan.notification_final_digest == digest
