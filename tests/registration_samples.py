"""Select the currently displayed document editions as an offline test participant."""
from legal_documents import ADMIN_DOCS, CLIENT_DOCS, current


def agreements(identity, *, client=False):
    with identity.product.connect() as db:
        return {item['kind']: item['version'] for item in current(db, CLIENT_DOCS if client else ADMIN_DOCS)}

def registration_proof(client, action, headers=None):
    """Solve the same one-use browser challenge in API-level tests."""
    from hashlib import sha256
    result = client.get('/registration/check', query_string={'action': action}, headers=headers).json
    number = next(i for i in range(result['limit'])
                  if sha256(f"{result['salt']}:{i}".encode()).hexdigest() == result['target'])
    return {'X-Registration-Proof': result['token']+'~'+str(number)}
