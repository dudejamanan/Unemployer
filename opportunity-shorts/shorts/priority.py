"""Conservative stipend ranking without changing published source facts."""
import re
from datetime import date

# Employers an Indian student is likely to recognize. Recognition drives search and
# browse demand, so these are published first; unknown employers still fill volume.
RECOGNIZED = {
    'google', 'alphabet', 'microsoft', 'amazon', 'aws', 'apple', 'meta', 'facebook',
    'netflix', 'nvidia', 'openai', 'anthropic', 'adobe', 'salesforce', 'oracle', 'ibm',
    'intel', 'qualcomm', 'samsung', 'cisco', 'dell', 'sap', 'uber', 'stripe', 'spotify',
    'notion', 'atlassian', 'github', 'gitlab', 'figma', 'canva', 'databricks', 'snowflake',
    'linkedin', 'paypal', 'visa', 'mastercard', 'goldman sachs', 'morgan stanley',
    'jpmorgan', 'jp morgan', 'deloitte', 'pwc', 'ey', 'ernst & young', 'kpmg', 'mckinsey',
    'bain', 'accenture', 'capgemini', 'cognizant', 'infosys', 'wipro', 'tcs',
    'tata consultancy services', 'tech mahindra', 'hcl', 'hcltech', 'mindtree', 'ltimindtree',
    'zoho', 'freshworks', 'postman', 'razorpay', 'cred', 'zerodha', 'groww', 'upstox',
    'paytm', 'phonepe', 'flipkart', 'myntra', 'meesho', 'nykaa', 'zomato', 'swiggy',
    'ola', 'oyo', 'makemytrip', 'bookmyshow', 'dream11', 'cars24', 'urban company',
    'byjus', "byju's", 'unacademy', 'vedantu', 'physicswallah', 'upgrad', 'scaler',
    'reliance', 'reliance jio', 'jio', 'airtel', 'bharti airtel', 'adani', 'mahindra',
    'bajaj', 'hdfc', 'icici', 'axis bank', 'sbi', 'kotak', 'maruti suzuki', 'hyundai',
    'tata motors', 'tata steel', 'larsen & toubro', 'l&t', 'itc', 'hindustan unilever',
    'asian paints', 'bosch', 'siemens', 'honeywell', 'ge', 'philips', 'abb',
    'texas instruments', 'amd', 'arm', 'micron', 'western digital', 'seagate',
    'walmart', 'target', 'goldman', 'barclays', 'hsbc', 'citi', 'citibank',
    'american express', 'wells fargo', 'bny mellon', 'nomura', 'ubs', 'db',
    'deutsche bank', 'isro', 'drdo', 'barc', 'bhel', 'ongc', 'ntpc', 'iocl', 'gail',
    'sail', 'coal india', 'hal', 'bel', 'nic', 'cdac', 'niti aayog', 'rbi',
    'servicenow', 'workday', 'twilio', 'cloudflare', 'datadog', 'mongodb', 'redis',
    'elastic', 'hashicorp', 'docker', 'jetbrains', 'unity', 'epic games', 'riot games',
    'sony', 'lg', 'xiaomi', 'oneplus', 'realme', 'vivo', 'oppo', 'nothing',
    'shopify', 'squarespace', 'wix', 'hubspot', 'zendesk', 'intercom', 'asana',
    'slack', 'zoom', 'dropbox', 'box', 'okta', 'crowdstrike', 'palo alto networks',
    'zscaler', 'fortinet', 'vmware', 'red hat', 'suse', 'canonical', 'hackerrank',
    'leetcode', 'codechef', 'geeksforgeeks', 'unstop', 'internshala', 'naukri',
    'thoughtworks', 'publicis sapient', 'nagarro', 'persistent systems', 'mphasis',
    'zs associates', 'sprinklr', 'browserstack', 'chargebee', 'icertis', 'druva',
    'hasura', 'juspay', 'pine labs', 'moengage', 'clevertap', 'whatfix', 'darwinbox',
}


SUFFIX_RE = re.compile(
    r'\b(?:private|pvt|limited|ltd|llp|inc|corporation|corp|technologies|technology'
    r'|tech|solutions|services|systems|labs|software|india|global|group|company|co'
    r'|consulting|digital|ventures)\b')


def recognition(company, extra=()):
    """1 when a student would plausibly recognize the employer, else 0."""
    plain = re.sub(r'\s+', ' ', re.sub(r"[^a-z0-9& ]", ' ', str(company or '').casefold())).strip()
    if not plain:
        return 0
    known = RECOGNIZED | {str(x).casefold().strip() for x in extra if str(x).strip()}
    # Compare the full name and the name without corporate suffixes, because a brand
    # may itself contain a word this strips ("Tata Consultancy Services").
    stripped = re.sub(r'\s+', ' ', SUFFIX_RE.sub(' ', plain)).strip()
    for name in (plain, stripped):
        if not name:
            continue
        if name in known:
            return 1
        # Match a leading brand token sequence, so "Google Operations Center" counts.
        words = name.split()
        for size in (3, 2, 1):
            if len(words) >= size and ' '.join(words[:size]) in known:
                return 1
    return 0


def compensation(text):
    text = (text or '').lower().strip()
    if re.search(r'\bunpaid\b|\bno stipend\b|\bvolunteer\b', text):
        return 0, 0.0
    # Compare only explicit INR amounts with an explicit pay period.
    if not re.search(r'₹|\binr\b|\brs\.?', text):
        return 1, 0.0
    values = []
    for number, suffix in re.findall(r'(\d[\d,]*(?:\.\d+)?)\s*(lakh|lac|lpa|k)?', text):
        amount = float(number.replace(',', ''))
        amount *= 100000 if suffix in ('lakh', 'lac', 'lpa') else 1000 if suffix == 'k' else 1
        values.append(amount)
    if not values:
        return 1, 0.0
    amount = min(values)  # Rank ranges by their disclosed lower bound.
    if amount == 0:
        return (0, 0.0) if max(values) == 0 else (1, 0.0)
    if re.search(r'year|annual|annum|lpa', text):
        amount /= 12
    elif not re.search(r'month|monthly', text):
        return 1, 0.0
    return 2, amount


# Restricted to one campus or batch: a careers Short about it is useless to nearly
# everyone who sees it. ("Campus Ambassador" roles are open to all students.)
RESTRICTED_RE = re.compile(
    r'\b(?:iit|iiit|nit|bits|iim)\b|campus (?:drive|hiring|placement|recruit\w*)|'
    r'\bfor (?:students|graduates) of\b|\boff.?campus drive\b', re.I)

# Role families that drew roughly twice the median views on this channel
# (Oct-Nov 2026: data/ML median 73, web/software 49, every other family 26-39).
DEMAND_RE = re.compile(
    r'\b(?:data|machine learning|ml|ai|artificial intelligence|deep learning|'
    r'software|developer|full.?stack|front.?end|back.?end|web|python|java|react|'
    r'cloud|devops|cyber.?security|sde)\b', re.I)

REMOTE_RE = re.compile(r'\bremote\b|work from home|\bwfh\b', re.I)


def audience_reach(row):
    """How many viewers this opening is actually relevant to, from -1 to 2."""
    row = dict(row)
    role = str(row.get('title') or '')
    where = str(row.get('location') or '')
    if RESTRICTED_RE.search(role):
        return -1
    return int(bool(DEMAND_RE.search(role))) + int(bool(REMOTE_RE.search(role + ' ' + where)))


def priority_key(row, today=None, urgent_days=3, recognized=()):
    row = dict(row)
    today = today or date.today()
    tier, amount = compensation(row.get('stipend_text'))
    try:
        deadline = date.fromisoformat(row.get('deadline') or '')
    except ValueError:
        deadline = date.max
    urgent = tier == 2 and 0 <= (deadline - today).days <= urgent_days
    known = recognition(row.get('company'), recognized)
    # A famous name still helps, but not for a role most viewers cannot apply to.
    appeal = known + audience_reach(row)
    return (-appeal, -tier, -int(urgent), -amount, deadline, -(row.get('score') or 0),
            str(row.get('posted_at') or ''), row['id'])
