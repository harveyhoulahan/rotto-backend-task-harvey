"""Query facets shared by the boards. Breadth comes from towns x keywords; each board applies its own paging."""
import os

UK_TOWNS = [t for t in os.getenv("UK_TOWNS", "").split("|") if t] or [
    "London", "Manchester", "Birmingham", "Leeds", "Glasgow", "Edinburgh", "Liverpool", "Bristol", "Sheffield",
    "Newcastle upon Tyne", "Nottingham", "Leicester", "Cardiff", "Belfast", "Coventry", "Bradford", "Brighton",
    "Hull", "Plymouth", "Southampton", "Portsmouth", "Reading", "Oxford", "Cambridge", "Milton Keynes", "Aberdeen",
    "Norwich", "York", "Swindon", "Derby", "Stoke-on-Trent", "Wolverhampton", "Sunderland", "Peterborough", "Luton",
    "Northampton", "Exeter", "Bournemouth", "Swansea", "Ipswich", "Warrington", "Preston", "Bolton", "Huddersfield",
    "Slough", "Watford", "Guildford", "Chelmsford", "Basingstoke", "Crawley", "Dundee", "Inverness", "Newport",
    "Wrexham", "Derry", "Lisburn", "Middlesbrough", "Blackpool", "Doncaster", "Wakefield", "Stockport", "Oldham",
    "Telford", "Gloucester", "Cheltenham", "Lincoln", "Worcester", "Bath", "Chester", "Carlisle", "Maidstone",
    "Canterbury", "Colchester", "Southend-on-Sea", "Stevenage", "Harrogate", "Salisbury", "Taunton", "Truro",
]

KEYWORDS = [k for k in os.getenv("KEYWORDS", "").split("|") if k] or [
    "", "nurse", "care assistant", "support worker", "teacher", "teaching assistant", "chef", "kitchen",
    "warehouse", "driver", "delivery", "cleaner", "receptionist", "administrator", "customer service",
    "sales", "retail", "manager", "assistant manager", "accountant", "finance", "analyst", "marketing",
    "hr", "recruitment", "engineer", "software engineer", "developer", "data", "it support", "project manager",
    "electrician", "plumber", "mechanic", "technician", "labourer", "security", "barista", "waiter",
    "pharmacist", "dentist", "doctor", "healthcare assistant", "social worker", "lawyer", "solicitor",
    "paralegal", "architect", "designer", "consultant", "operations", "supply chain", "procurement",
    "estate agent", "lettings", "insurance", "banking", "payroll", "bookkeeper", "executive assistant",
    "personal trainer", "beauty", "hairdresser", "childcare", "nursery", "carer", "housekeeper", "porter",
    "forklift", "picker packer", "machine operator", "production operative", "quality", "maintenance",
    "cnc", "welder", "fitter", "surveyor", "civil engineer", "mechanical engineer", "electrical engineer",
    "scientist", "laboratory", "research", "graduate", "apprentice", "intern", "part time", "weekend",
    "night shift", "remote", "work from home", "hybrid", "contract", "temporary", "director", "head of",
]
