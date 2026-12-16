"""
The fixed Topic Tags vocabulary.

Topic Tags used to be free text from the model, which produced 2,660
distinct tags (57% used once) and pushed the Main KB schema past Notion's
size limit. The model now chooses only from TOPIC_TAGS (enforced by the
response schema), so the Notion multi-select never gains new options.

Deliberately excluded (approved 2026-12-16):
- "Robotics" and "Physical AI": the whole knowledge base is about these,
  so as tags they filter nothing.
- Funding, Investment, Research, Policy, Partnership: already captured by
  the Category property.

To change the vocabulary, edit TOPIC_TAGS and add the same options to the
Topic Tags property in Notion; a tag missing from Notion would be created
as a new option on first use.
"""

import re
from typing import Dict, Iterable, List

TOPIC_TAG_GROUPS: Dict[str, List[str]] = {
    "Robot types": [
        "Humanoids",
        "Industrial Robots & Cobots",
        "Mobile Robots (AMR/AGV)",
        "Drones & UAVs",
        "Autonomous Vehicles",
        "Quadrupeds",
        "Surgical & Medical Robots",
        "Exoskeletons & Wearables",
        "Marine & Underwater Robots",
        "Service & Home Robots",
    ],
    "Technology": [
        "Foundation Models & VLA",
        "World Models",
        "Simulation & Digital Twins",
        "Robot Learning",
        "Manipulation & Dexterity",
        "Tactile & Sensing",
        "Perception & Vision",
        "Navigation & Autonomy",
        "Robot Training Data",
        "AI Chips & Edge Compute",
        "Actuators & Hardware",
        "Robot Safety",
        "Benchmarks & Evaluation",
        "Open Source",
        "Human-Robot Interaction",
        "Agentic AI",
        "Cybersecurity",
    ],
    "Industries": [
        "Manufacturing",
        "Automotive",
        "Semiconductors & Electronics",
        "Logistics & Warehousing",
        "Healthcare",
        "Agriculture",
        "Construction",
        "Mining & Energy",
        "Defense",
        "Shipbuilding & Maritime",
        "Retail & Food",
        "Scientific Labs",
        "Infrastructure & Utilities",
        "Data Centers",
    ],
    "Policy & geopolitics": [
        "Export Controls",
        "AI Regulation",
        "Standards & Certification",
        "Trade & Tariffs",
        "National Security",
        "US–China",
        "Industrial Policy",
        "Outbound Investment Rules",
        "Ethics & Liability",
        "Government Programs",
    ],
    "Business": [
        "M&A",
        "IPO & Public Markets",
        "Venture Capital",
        "Valuations",
        "Market Analysis",
        "Commercial Deployment",
        "Supply Chain",
        "Workforce & Jobs",
        "Startups",
        "Big Tech",
        "Events & Conferences",
        "Company Launches",
    ],
    "Regions": [
        "India",
        "China",
        "United States",
        "Europe",
        "Japan",
        "South Korea",
        "Middle East",
        "Southeast Asia",
        "Global",
    ],
}

TOPIC_TAGS: List[str] = [tag for group in TOPIC_TAG_GROUPS.values() for tag in group]

MAX_TAGS_PER_ARTICLE = 5

# Old tags that map to nothing on purpose (see module docstring), plus
# generic words that carry no topic.
DROPPED_TAGS = {
    "robotics", "physical ai", "funding", "investment", "investments", "research",
    "policy", "partnership", "partnerships", "ai", "technology", "innovation",
    "ai news", "robotics news", "news", "trends", "technology trends", "discourse",
    "ai technology", "ai technologies", "ai development", "ai applications",
    "ai integration", "ai trends", "ai impact", "collaboration", "engineering",
    "ai robotics", "automation", "other",
    # As broad as "Physical AI" for this knowledge base.
    "embodied ai", "embodied intelligence", "physical intelligence",
}

# (pattern, tag) rules applied to lower-cased old tags. A tag can match
# several rules; the tail the rules miss is mapped by the model.
_RULES = [
    (r"humanoid", "Humanoids"),
    (r"\bcobot|industrial robot|robotic arm|robot arm", "Industrial Robots & Cobots"),
    (r"\bamr\b|\bagv\b|mobile robot|autonomous mobile", "Mobile Robots (AMR/AGV)"),
    (r"drone|\buav|unmanned aerial", "Drones & UAVs"),
    (r"autonomous vehicle|autonomous driving|self-driving car|robotaxi|\badas\b", "Autonomous Vehicles"),
    (r"quadruped|legged robot|robot dog", "Quadrupeds"),
    (r"surgical|medical robot", "Surgical & Medical Robots"),
    (r"exoskeleton|wearable robot", "Exoskeletons & Wearables"),
    (r"underwater|marine robot|unmanned surface|autonomous vessel", "Marine & Underwater Robots"),
    (r"service robot|home robot|household robot|consumer robot", "Service & Home Robots"),
    (r"foundation model|\bvla\b|vision-language-action|large language model|\bllm", "Foundation Models & VLA"),
    (r"world model", "World Models"),
    (r"simulation|digital twin|sim-to-real|sim2real", "Simulation & Digital Twins"),
    (r"reinforcement learning|imitation learning|robot learning|machine learning", "Robot Learning"),
    (r"manipulation|dexterity|dexterous|grasping", "Manipulation & Dexterity"),
    (r"tactile|sensing|sensor|lidar", "Tactile & Sensing"),
    (r"perception|computer vision|machine vision", "Perception & Vision"),
    (r"navigation|\bslam\b", "Navigation & Autonomy"),
    (r"training data|data collection|robot data|dataset|teleoperation|robot training", "Robot Training Data"),
    (r"\bchip|semiconductor|\bgpu|edge ai|edge comput|ai hardware", "AI Chips & Edge Compute"),
    (r"actuator|robot hardware|robot joint|gearbox", "Actuators & Hardware"),
    (r"ai safety|robot safety|^safety$|safety standard", "Robot Safety"),
    (r"benchmark|evaluation", "Benchmarks & Evaluation"),
    (r"open source|open-source", "Open Source"),
    (r"human-robot|hri\b", "Human-Robot Interaction"),
    (r"agentic|ai agent", "Agentic AI"),
    (r"cyber", "Cybersecurity"),
    (r"manufactur|factory|industrial automation", "Manufacturing"),
    (r"automotive|\bev\b|electric vehicle", "Automotive"),
    (r"semiconductor|electronics", "Semiconductors & Electronics"),
    (r"logistic|warehouse|supply chain automation|parcel", "Logistics & Warehousing"),
    (r"healthcare|health care|hospital|medical", "Healthcare"),
    (r"agricultur|farm", "Agriculture"),
    (r"construction", "Construction"),
    (r"mining|\benergy\b|oil and gas|renewable", "Mining & Energy"),
    (r"defen[cs]e|military", "Defense"),
    (r"shipbuild|maritime|shipping", "Shipbuilding & Maritime"),
    (r"retail|restaurant|food", "Retail & Food"),
    (r"self-driving lab|lab automation|scientific", "Scientific Labs"),
    (r"^(?!.*\b(ai|data|compute|cloud)\b).*infrastructure|utilit", "Infrastructure & Utilities"),
    (r"data cent|ai infrastructure|compute infrastructure|cloud comput", "Data Centers"),
    (r"export control|export regulation|export polic|export restriction", "Export Controls"),
    (r"regulat|legislat|ai act|compliance|governance|\blaw\b|laws\b|ai policy|robotics policy|eu policy", "AI Regulation"),
    (r"standard|certification", "Standards & Certification"),
    (r"tariff|trade", "Trade & Tariffs"),
    (r"national security", "National Security"),
    (r"us-china|us–china|u\.s\.-china|china-us|geopolitic", "US–China"),
    (r"industrial policy|subsid|incentive|\bpli\b", "Industrial Policy"),
    (r"outbound investment|coins act", "Outbound Investment Rules"),
    (r"ethic|liabilit", "Ethics & Liability"),
    (r"government|public sector", "Government Programs"),
    (r"acquisition|merger|\bm&a\b", "M&A"),
    (r"\bipo\b|stock|public market|listing", "IPO & Public Markets"),
    (r"venture capital|\bvc\b|seed|series [a-f]\b|startup funding|robotics funding|ai funding", "Venture Capital"),
    (r"valuation|unicorn", "Valuations"),
    (r"market analysis|market trend|market growth|market research|robotics market|industry trend|investment trend|funding trend", "Market Analysis"),
    (r"deployment|commerciali", "Commercial Deployment"),
    (r"supply chain", "Supply Chain"),
    (r"workforce|job|labor|labour|employment", "Workforce & Jobs"),
    (r"startup", "Startups"),
    (r"big tech|nvidia|google|microsoft|amazon|meta\b|apple|tesla", "Big Tech"),
    (r"conference|\bces\b|\bexpo\b|summit|\bevents?\b|workshop", "Events & Conferences"),
    (r"product launch|launch", "Company Launches"),
    (r"\bindia", "India"),
    (r"china|chinese", "China"),
    (r"\bus\b|u\.s\.|united states|american", "United States"),
    (r"europe|\beu\b", "Europe"),
    (r"japan", "Japan"),
    (r"korea", "South Korea"),
    (r"middle east|uae|saudi|abu dhabi|dubai|israel", "Middle East"),
    (r"southeast asia|singapore|asean|vietnam|indonesia|thailand|malaysia", "Southeast Asia"),
    (r"global", "Global"),
]
_COMPILED_RULES = [(re.compile(p), tag) for p, tag in _RULES]
_CANONICAL_BY_LOWER = {t.lower(): t for t in TOPIC_TAGS}


def map_by_rules(old_tag: str) -> List[str]:
    """
    Map one old free-text tag to approved tags using exact matches and
    keyword rules. Returns [] for dropped tags and for tags no rule covers.
    """
    lowered = old_tag.strip().lower()
    if not lowered or lowered in DROPPED_TAGS:
        return []
    if lowered in _CANONICAL_BY_LOWER:
        return [_CANONICAL_BY_LOWER[lowered]]
    matches: List[str] = []
    for pattern, tag in _COMPILED_RULES:
        if pattern.search(lowered) and tag not in matches:
            matches.append(tag)
    return matches


def clean_topic_tags(tags: Iterable[str], limit: int = MAX_TAGS_PER_ARTICLE) -> List[str]:
    """Keep only approved tags, de-duplicated, in order, capped at `limit`."""
    result: List[str] = []
    for tag in tags:
        canonical = _CANONICAL_BY_LOWER.get(str(tag).strip().lower())
        if canonical and canonical not in result:
            result.append(canonical)
    return result[:limit]
