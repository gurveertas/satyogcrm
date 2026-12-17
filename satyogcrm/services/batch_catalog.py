import re


OFFICIAL_BATCHES = (
    "7:00–8:00 AM",
    "10:00–11:00 AM",
    "5:30–6:30 PM",
    "7:00–8:00 PM",
)


BATCH_ALIASES = (
    r"(?:morning)?(?:6(?::00)?|7(?::00|:30)?)am|(?:6(?::00)?(?:am)?-7(?::00)?am|7(?::00)?(?:am)?-8(?::00)?am)",
    r"10(?::00)?am|10(?::00)?(?:am)?-11(?::00)?am",
    r"5:30pm|5:30(?:pm)?-6:30pm",
    r"7(?::00)?pm|7(?::00)?(?:pm)?-8(?::00)?pm",
)


def canonical_batch(name):
    label = name.strip()
    normalized = re.sub(r"\s+", "", label.casefold()).replace("–", "-").replace("—", "-")
    normalized = normalized.replace("to", "-").replace(".", ":")
    for batch, aliases in zip(OFFICIAL_BATCHES, BATCH_ALIASES):
        if re.fullmatch(aliases, normalized):
            return batch
    return label


def batch_names():
    return list(OFFICIAL_BATCHES)
