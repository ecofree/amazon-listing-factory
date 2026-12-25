"""Reliability invariants folded into the existing production cases."""
from copy import deepcopy


def registered_calls(journal,kind):
    return sum(row['count'] for row in journal['requests'].values() if row['kind']==kind)
