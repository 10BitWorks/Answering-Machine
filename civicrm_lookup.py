import httpx
import json
import os
import re
from loguru import logger

async def lookup_contact_by_name(full_name: str):
    """
    Queries CiviCRM for a contact by display_name and returns their phone numbers.
    Uses APIv4 chaining to get all phones in a single call.
    """
    url = os.getenv("CIVICRM_API_URL")
    if not url:
        logger.error("CIVICRM_API_URL not set")
        return []
    
    # Ensure URL ends with the correct endpoint for Contact.get
    if not url.endswith("Contact/get"):
        url = url.rstrip("/") + "/Contact/get"
    
    api_key = os.getenv("CIVICRM_API_KEY")
    site_key = os.getenv("CIVICRM_SITE_KEY")
    
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded"
    }
    
    # Split name for fuzzy matching
    name_parts = full_name.strip().split()
    if len(name_parts) >= 2:
        first = name_parts[0]
        last = " ".join(name_parts[1:])
        where_exact = [
            ["OR", [
                ["display_name", "=", full_name],
                ["AND", [["nick_name", "=", first], ["last_name", "=", last]]],
                ["AND", [["first_name", "=", first], ["last_name", "=", last]]]
            ]]
        ]
        where_contains = [
            ["OR", [
                ["display_name", "CONTAINS", full_name],
                ["AND", [["nick_name", "CONTAINS", first], ["last_name", "CONTAINS", last]]]
            ]]
        ]
    else:
        where_exact = [
            ["OR", [
                ["display_name", "=", full_name],
                ["nick_name", "=", full_name],
                ["first_name", "=", full_name],
                ["last_name", "=", full_name]
            ]]
        ]
        where_contains = [
            ["OR", [
                ["display_name", "CONTAINS", full_name],
                ["nick_name", "CONTAINS", full_name],
                ["first_name", "CONTAINS", full_name],
                ["last_name", "CONTAINS", full_name]
            ]]
        ]
        
    # First try exact match
    params = {
        "select": ["display_name", "first_name", "last_name"],
        "where": where_exact,
        "limit": 5,
        "chain": {
            "phones": ["Phone", "get", {
                "where": [["contact_id", "=", "$id"]],
                "select": ["id", "phone", "location_type_id:label", "is_primary"]
            }]
        }
    }
    
    body = {
        "api_key": api_key,
        "key": site_key,
        "params": json.dumps(params)
    }
    
    # Retry transient backend failures (the CiviCRM backend intermittently
    # 503s - masking that as "not found" made the bot falsely tell callers
    # a known contact didn't exist, Canaan Wilson call 2026-12-22).
    # Returns None on backend failure (distinct from [] = genuinely not found).
    for attempt in range(2):
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(url, headers=headers, data=body)
                response.raise_for_status()
                data = response.json()

                # If exact match yields 0, try CONTAINS
                if not data.get("values"):
                    params["where"] = where_contains
                    body["params"] = json.dumps(params)
                    response = await client.post(url, headers=headers, data=body)
                    response.raise_for_status()
                    data = response.json()

            if data.get("is_error"):
                logger.error(f"CiviCRM API error: {data.get('error_message')}")
                return []

            contacts = []
            for val in data.get("values", []):
                contact = {
                    "display_name": val.get("display_name"),
                    "phones": []
                }
                
                seen_numbers = set()
                # Sort phones so primary comes first
                sorted_phones = sorted(val.get("phones", []), key=lambda x: not x.get("is_primary", False))
                
                for phone_rec in sorted_phones:
                    # Sanitize phone number (strip non-digits, but keep + for E.164)
                    raw_phone = phone_rec.get("phone", "")
                    clean_phone = re.sub(r'[^\d+]', '', raw_phone)
                    
                    if clean_phone:
                        # Normalize for deduplication (strip leading +1 or 1)
                        dedup_phone = re.sub(r'^\+?1', '', clean_phone) if len(clean_phone) >= 10 else clean_phone
                        if dedup_phone not in seen_numbers:
                            seen_numbers.add(dedup_phone)
                            contact["phones"].append({
                                "id": phone_rec.get("id"),
                                "label": phone_rec.get("location_type_id:label", "Other"),
                                "is_primary": phone_rec.get("is_primary", False)
                            })
                
                contacts.append(contact)
            
            return contacts
            
        except Exception as e:
            logger.error(f"CiviCRM lookup attempt {attempt + 1} failed: {e}")
            if attempt < 1:
                await asyncio.sleep(2.0)

    logger.error(f"Failed to lookup CiviCRM contact after retry: {url}")
    return None

def format_disambiguation_message(contacts):
    """
    Helps format a message for the LLM when multiple options are found.
    """
    if not contacts:
        return "No contact found with that name."
    
    if len(contacts) > 1:
        details = []
        for i, c in enumerate(contacts, 1):
            phone_labels = [f"{p['label']} [phone_id={p['id']}]" for p in c['phones']]
            if phone_labels:
                details.append(f"({i}) {c['display_name']} with {', '.join(phone_labels)}")
            else:
                details.append(f"({i}) {c['display_name']} (no phone)")
        return f"I found multiple contacts matching that name: {', '.join(details)}. Could you be more specific about which one?"
    
    contact = contacts[0]
    phones = contact["phones"]
    
    if not phones:
        return f"I found {contact['display_name']}, but they don't have a phone number on file."
    
    if len(phones) == 1:
        return None # Success!
    
    # Multiple phones for one contact
    options = [f"{p['label']} [phone_id={p['id']}]" for p in phones]
    return f"I found multiple numbers for {contact['display_name']}: {', '.join(options)}. Which one should I call?"

async def resolve_phone_id(phone_id: int) -> str | None:
    """
    Resolves a CiviCRM Phone record ID to its actual phone number string.
    """
    url = os.getenv("CIVICRM_API_URL")
    if not url:
        return None
    url = url.replace("Contact/get", "Phone/get")
    if not url.endswith("Phone/get"):
        url = url.rstrip("/") + "/Phone/get"
        
    api_key = os.getenv("CIVICRM_API_KEY")
    site_key = os.getenv("CIVICRM_SITE_KEY")
    
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded"
    }
    
    params = {
        "select": ["phone"],
        "where": [["id", "=", phone_id]],
        "limit": 1
    }
    
    body = {
        "api_key": api_key,
        "key": site_key,
        "params": json.dumps(params)
    }
    
    try:
        async with httpx.AsyncClient(timeout=4.5) as client:
            response = await client.post(url, headers=headers, data=body)
            response.raise_for_status()
            data = response.json()
            if data.get("is_error") or not data.get("values"):
                return None
            return data["values"][0].get("phone")
    except Exception as e:
        logger.error(f"Failed to resolve phone ID: {e}")
        return None

async def lookup_contact_by_phone(phone_number: str):
    """
    Queries CiviCRM for a contact by phone number and returns their first name or display name.
    """
    url = os.getenv("CIVICRM_API_URL")
    if not url:
        return None
    
    # Switch endpoint from Contact/get to Phone/get if necessary
    url = url.replace("Contact/get", "Phone/get")
    if not url.endswith("Phone/get"):
        url = url.rstrip("/") + "/Phone/get"
    
    api_key = os.getenv("CIVICRM_API_KEY")
    site_key = os.getenv("CIVICRM_SITE_KEY")
    
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded"
    }
    
    # Strip to digits for better matching
    clean_phone = re.sub(r'[^\d]', '', phone_number)
    if not clean_phone:
        return None
        
    # Match the last 10 digits to handle country codes
    match_phone = clean_phone[-10:] if len(clean_phone) >= 10 else clean_phone
    
    params = {
        "select": ["contact_id.first_name", "contact_id.display_name", "contact_id.nick_name", "contact_id"],
        "where": [["phone", "LIKE", f"%{match_phone}%"]],
        "limit": 1
    }
    
    body = {
        "api_key": api_key,
        "key": site_key,
        "params": json.dumps(params)
    }
    
    # Retry transient backend failures: returning None here masks a backend
    # outage as "unrecognized caller" (Canaan Wilson call 2026-12-22, where the
    # CiviCRM backend 503-flapped). None on failure, result on success.
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=4.5) as client:
                response = await client.post(url, headers=headers, data=body)
                response.raise_for_status()
                data = response.json()
                
                if data.get("is_error") or not data.get("values"):
                    return None
                    
                val = data["values"][0]
                name = val.get("contact_id.first_name") or val.get("contact_id.display_name")
                display_name = val.get("contact_id.display_name")
                first_name = val.get("contact_id.first_name")
                nick_name = val.get("contact_id.nick_name")
                contact_id = val.get("contact_id")
                
                if name and contact_id:
                    return {
                        "name": name, 
                        "display_name": display_name,
                        "first_name": first_name,
                        "nick_name": nick_name,
                        "contact_id": contact_id
                    }
                return None
                
        except Exception as e:
            logger.error(f"Failed to lookup CiviCRM phone (attempt {attempt + 1}): {e}")
            if attempt < 1:
                await asyncio.sleep(2.0)

    logger.error("Failed to lookup CiviCRM phone after retry")
    return None
