"""
PURPOSE:    GST state / UT codes (the first two digits of a GSTIN), used to validate outlet and delivery-address states
            and, in 5a-2, to decide the place of supply (intra-state CGST + SGST vs inter-state IGST).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.customers (address validation), modules.outlets (GSTIN prefix == state code), pricing (5a-2)

RULE: only CURRENT codes are accepted for new data. 25 (Daman and Diu) merged into 26 in 2020; 28 is the pre-2014
      Andhra Pradesh code (new registrations use 37); 97 (Other Territory) and 99 (Centre Jurisdiction) are not
      delivery destinations. Changing this list is a code change (reviewed), not data.
"""

from __future__ import annotations

from types import MappingProxyType

GST_STATES: MappingProxyType[str, str] = MappingProxyType(
    {
        "01": "Jammu and Kashmir",
        "02": "Himachal Pradesh",
        "03": "Punjab",
        "04": "Chandigarh",
        "05": "Uttarakhand",
        "06": "Haryana",
        "07": "Delhi",
        "08": "Rajasthan",
        "09": "Uttar Pradesh",
        "10": "Bihar",
        "11": "Sikkim",
        "12": "Arunachal Pradesh",
        "13": "Nagaland",
        "14": "Manipur",
        "15": "Mizoram",
        "16": "Tripura",
        "17": "Meghalaya",
        "18": "Assam",
        "19": "West Bengal",
        "20": "Jharkhand",
        "21": "Odisha",
        "22": "Chhattisgarh",
        "23": "Madhya Pradesh",
        "24": "Gujarat",
        "26": "Dadra and Nagar Haveli and Daman and Diu",
        "27": "Maharashtra",
        "29": "Karnataka",
        "30": "Goa",
        "31": "Lakshadweep",
        "32": "Kerala",
        "33": "Tamil Nadu",
        "34": "Puducherry",
        "35": "Andaman and Nicobar Islands",
        "36": "Telangana",
        "37": "Andhra Pradesh",
        "38": "Ladakh",
    }
)


def is_valid_state_code(code: str) -> bool:
    """True for a current GST state / UT code (two digits, in GST_STATES)."""
    return code in GST_STATES


def gstin_matches_state(gstin: str, state_code: str) -> bool:
    """A GSTIN's first two digits ARE its state code; an outlet's GSTIN must belong to the outlet's state."""
    return len(gstin) >= 2 and gstin[:2] == state_code
