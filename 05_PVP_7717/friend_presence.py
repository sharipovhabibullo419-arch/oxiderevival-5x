"""Snapshot only authenticated, initialized game sessions; no names or IPs."""
import re

def verified_accounts(sessions):
    accounts=set()
    for s in sessions:
        account=getattr(s,'_verified_playfab_account',None)
        if (isinstance(account,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}',account)
                and account==getattr(s,'account',None) and getattr(s,'spawned',False)
                and getattr(s,'initialized',False) and not getattr(s,'_private_gate',False)
                and not getattr(s,'is_test_bot',False) and not getattr(s,'kicked',False)):
            accounts.add(account)
    return tuple(sorted(accounts))[:512]
