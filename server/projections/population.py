"""Read-only population helpers for Semantics 1-20 projections."""
from collections import defaultdict

from engine.position_history import account_balances_at

from .envelope import ProjectionRequestError


class PopulationProjectionError(ProjectionRequestError):
    def __init__(self):
        super().__init__('Population history is unavailable at the selected day.')


def population_at(store, tick: int) -> dict[int, dict] | None:
    """Return None under Semantics 1-20 so pre-21 projections stay intact."""
    return None


def population_counts(population: dict[int, dict] | None) -> dict:
    if population is None:
        return {}
    residents = sum(item['state'] == 'resident' for item in population.values())
    return dict(known_living_population=len(population), resident_population=residents,
                known_living_outside=len(population) - residents)


def local_ids(population: dict[int, dict]) -> set[int]:
    return {aid for aid, item in population.items() if item['state'] == 'resident'}


def resident_regions_at(store, agents: list[dict], tick: int, population: dict[int, dict]) -> dict:
    return {}


def cash_by_person_at(store, tick: int) -> dict[int, dict[str, int]]:
    """Keep currencies separate and include retained historical cash wallets."""
    cash = defaultdict(lambda: defaultdict(int))
    for account in account_balances_at(store, tick):
        if account['owner_type'] == 'agent' and account['kind'] in {'checking', 'savings', 'fx'}:
            cash[account['owner_id']][account['currency_code']] += int(account['amount_cents'])
    return {aid: dict(sorted(amounts.items())) for aid, amounts in cash.items()}


def resident_presence_at(store, tick: int, population: dict[int, dict]) -> list[dict]:
    """Filter local presence before anonymizing licensing-office occupancy."""
    allowed = local_ids(population)
    visible, offices = [], {}
    for row in store.query(
            'SELECT ep.tick,ep.slot,ep.agent_id,a.name,a.role,a.occupation,'
            'ep.place_id,p.name AS place_name,p.kind AS place_kind,p.x,p.y,ep.source_type,ep.priority '
            'FROM effective_presence ep JOIN agents a ON a.id=ep.agent_id '
            'JOIN places p ON p.id=ep.place_id WHERE ep.tick=? ORDER BY ep.slot,ep.place_id,ep.agent_id', (tick,)):
        if row['agent_id'] not in allowed:
            continue
        item = dict(row)
        if item['place_kind'] != 'licensing_office':
            visible.append(item)
            continue
        key = item['slot'], item['place_id']
        if key not in offices:
            item.update(agent_id=None, name=None, role=None, occupation=None,
                        source_type='privacy_aggregate', priority=None, occupancy=0)
            offices[key] = item
        offices[key]['occupancy'] += 1
    return [*visible, *offices.values()]
