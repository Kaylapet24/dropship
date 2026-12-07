"""Convert an eBay ship-to address into AliExpress's logistics_address format."""
import re

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "GU": "Guam", "VI": "Virgin Islands", "AS": "American Samoa",
    "MP": "Northern Mariana Islands", "AA": "Armed Forces Americas", "AE": "Armed Forces Europe",
    "AP": "Armed Forces Pacific",
}

PHONE_COUNTRY = {"US": "+1", "CA": "+1", "GB": "+44", "AU": "+61", "DE": "+49", "FR": "+33"}


def to_ali_address(ship_to: dict, fallback_phone: str = "") -> tuple[dict, list[str]]:
    """Returns (address, missing_fields)."""
    country = (ship_to.get("country") or "").upper()
    state = (ship_to.get("state") or "").strip()
    if country == "US":
        state = US_STATES.get(state.upper(), state)
    phone = re.sub(r"\D", "", ship_to.get("phone") or "") or re.sub(r"\D", "", fallback_phone or "")
    if country in ("US", "CA") and len(phone) == 11 and phone.startswith("1"):
        phone = phone[1:]
    zip_code = (ship_to.get("zip") or "").strip()
    if country == "US":
        zip_code = zip_code[:5]
    addr = {
        "full_name": ship_to.get("full_name", "").strip(),
        "contact_person": ship_to.get("full_name", "").strip(),
        "address": ship_to.get("address1", "").strip(),
        "address2": (ship_to.get("address2") or "").strip(),
        "city": ship_to.get("city", "").strip(),
        "province": state,
        "zip": zip_code,
        "country": country,
        "mobile_no": phone,
        "phone_country": PHONE_COUNTRY.get(country, ""),
    }
    required = ["full_name", "address", "city", "province", "zip", "country", "mobile_no"]
    missing = [k for k in required if not addr[k]]
    if not addr["address2"]:
        addr.pop("address2")
    return addr, missing
