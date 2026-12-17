"""
Entities: one Notion page per company, person, lab, agency or product,
linked to Main KB articles through the "Entities" relation.

Key Entities used to be a multi-select; every new name became a select
option until the Main KB schema hit Notion's size limit, so it became a
comma-separated text column. A relation to a separate Entities database
gives filtering by entity ("Entities contains Nvidia") without growing
the Main KB schema, because related pages are rows, not options.

Name matching: names are compared by entity_key(), which lower-cases,
drops punctuation and legal suffixes, so "InSpatio Inc." and "Inspatio"
are one entity. Countries, regions and broad terms ("AI", "Robotics")
never become entities; regions are covered by Topic Tags.
"""

import re
import time
from typing import Dict, Iterable, List, Optional

from logger import setup_logger

logger = setup_logger("entities")

ENTITY_TYPES = [
    "Company",
    "Person",
    "University or lab",
    "Government or regulator",
    "Product or technology",
    "Other",
]

GENERIC_ENTITIES = {
    "ai", "artificial intelligence", "physical ai", "embodied ai", "embodied intelligence",
    "generative ai", "robotics", "robots", "robot", "humanoid robots", "humanoid robot",
    "humanoids", "autonomous vehicles", "drones", "government", "startups", "industry",
    "us", "usa", "united states", "america", "china", "india", "japan", "south korea", "korea",
    "taiwan", "singapore", "europe", "eu", "european union", "uk", "united kingdom", "germany",
    "france", "uae", "middle east", "global", "asia", "north america",
}

NAME_PROPERTY = "Name"
TYPE_PROPERTY = "Type"
RELATION_PROPERTY = "Entities"          # on Main KB
BACK_RELATION_PROPERTY = "Articles"     # on Entities


def entity_key(name: str) -> str:
    """Matching key: lower case, no punctuation or legal suffixes."""
    key = re.sub(r"[^a-z0-9 ]", " ", str(name).lower())
    key = re.sub(r"\b(inc|ltd|llc|corp|corporation|co|plc|gmbh|ag|sa|limited)\b", " ", key)
    return " ".join(key.split())


def entity_names(values) -> List[str]:
    """
    Names from a key_entities value: a list of strings, a list of
    {"name", "type"} objects, or comma-separated text.
    """
    if not values:
        return []
    if isinstance(values, str):
        values = values.split(",")
    names = []
    for v in values:
        name = v.get("name", "") if isinstance(v, dict) else str(v)
        name = " ".join(name.split())
        if name:
            names.append(name)
    return names


def is_specific(name: str) -> bool:
    key = entity_key(name)
    return bool(key) and key not in GENERIC_ENTITIES and len(key) > 1


def specific_keys(values) -> set:
    return {entity_key(n) for n in entity_names(values) if is_specific(n)}


class EntityIndex:
    """
    Maps entity keys to Entities page IDs, creating pages on demand.
    Load once per run; lookups after that are in memory.
    """

    def __init__(self, database_id: str):
        from notion_client import parse_page_properties, query_database

        self.database_id = database_id
        self.ids: Dict[str, str] = {}
        for page in query_database(database_id):
            props = parse_page_properties(page)
            key = entity_key(props.get(NAME_PROPERTY, ""))
            if key and key not in self.ids:
                self.ids[key] = props["id"]
        logger.info(f"EntityIndex: {len(self.ids)} entities loaded")

    def get_or_create(self, name: str, entity_type: str = "Other") -> Optional[str]:
        from notion_client import _format_rich_text, create_page

        if not is_specific(name):
            return None
        key = entity_key(name)
        if key in self.ids:
            return self.ids[key]
        props = {
            NAME_PROPERTY: {"title": _format_rich_text(" ".join(name.split()))},
            TYPE_PROPERTY: {"select": {"name": entity_type if entity_type in ENTITY_TYPES else "Other"}},
        }
        page_id = create_page(self.database_id, props)
        time.sleep(0.34)
        self.ids[key] = page_id
        return page_id

    def ids_for(self, values) -> List[str]:
        """Page IDs for a key_entities value, creating missing entities."""
        types = {}
        if isinstance(values, list):
            for v in values:
                if isinstance(v, dict):
                    types[entity_key(v.get("name", ""))] = v.get("type", "Other")
        result: List[str] = []
        for name in entity_names(values):
            pid = self.get_or_create(name, types.get(entity_key(name), "Other"))
            if pid and pid not in result:
                result.append(pid)
        return result[:100]  # Notion accepts at most 100 relations per write
