"""
app/services/task_intent.py — decide whether a spoken clause is a GENUINE task, and phrase it professionally.

Used by the stand-up summarizer (`work_summarizer.summarize_work_update`) and the meetings review
pipeline (`work_summarizer.extract_action_items`). Works on English, Hinglish/Hindi and
Gujlish/Gujarati (Roman script and native Devanagari / Gujarati script), because Whisper output
for code-mixed speech often keeps romanised words.

    is_social_or_noise(text)   greetings, farewells, thanks, praise, small talk, acknowledgements,
                               laughter and fillers → never a task
    has_task_signal(text)      an action verb, an obligation/plan marker, a request or a deadline
    is_genuine_task(text)      not social AND has a task signal
    professionalize(text)      remove fillers/slang/profanity, rewrite Hinglish/Gujlish word order
                               ("login bug fix karna hai" → "Fix login bug"), capitalise
"""
from __future__ import annotations

import re
import unicodedata

# ── Social / noise vocabulary (lower-case, Roman + native scripts) ─────────────
_SOCIAL_PHRASES = [
    # greetings & synonyms
    r"hi+", r"hey+", r"heya+", r"hello+", r"hel+o+", r"hullo", r"hiya", r"howdy", r"yo", r"greetings",
    r"good (?:morning|afternoon|evening|night|day|eve)", r"gm", r"gn", r"morning", r"evening",
    r"warm greetings", r"(?:nice|good|great|pleased|glad|lovely) to (?:meet|see) (?:you|u|everyone|all|y'?all)",
    r"glad to be here", r"hope (?:you(?:'re| are)|everyone is|everybody is|all are) (?:doing )?(?:well|good|fine|great|safe)",
    r"welcome(?: aboard)?(?: (?:everyone|all|team|guys|back))?",
    r"good to see (?:you|everyone|all)", r"(?:glad|nice|great|lovely) (?:talking|speaking|chatting|catching up) (?:to|with) (?:you|everyone|all)",
    r"namaste+", r"namaskar(?:am)?", r"pranam", r"charan sparsh", r"ram ram", r"jai hind",
    r"suprabhat", r"shubh prabhat", r"shubh ratri", r"shubh sandhya", r"shubh din", r"khush raho",
    r"jai (?:shree|shri) krishna", r"jay shree krishna", r"jay swaminarayan", r"radhe radhe",
    r"salaam(?: alaikum)?", r"salam(?: alaikum)?", r"assalamu alaikum", r"walaikum assalam",
    r"adaab", r"sat sri akal(?: ji)?", r"vanakkam", r"kemon acho", r"kasa kay",
    r"kem cho", r"kem chho", r"tame kem cho", r"majama", r"maza ma", r"shanti che",
    r"kaise ho", r"kaise hai(?:n)?(?: aap)?", r"kya haal(?: hai| chaal)?", r"kya chal raha hai",
    r"sab (?:badhiya|theek|thik|saru)(?: hai| che)?",
    r"how (?:are|r) (?:you|u|things)(?: all| guys| doing| going)?",
    r"how have (?:you|u) been", r"how's it going", r"what'?s up", r"wassup", r"sup",
    r"i(?:'m| am) (?:doing )?(?:fine|good|great|well|ok|okay)",
    # farewells & synonyms (including farewells referencing tomorrow / next week so they never become tasks)
    r"bye+", r"by+e+", r"byee+", r"bye bye", r"byebye", r"bye for now", r"good ?bye", r"bbye", r"adieu", r"farewell",
    r"(?:see|catch|talk to|speak to|speak with|chat with) (?:you|ya|u)(?: (?:all|guys|everyone|soon|later|tomorrow|tonight|monday|tuesday|wednesday|thursday|friday|saturday|sunday|next week))?",
    r"catch up (?:later|tomorrow|soon|next week)", r"speak soon", r"talk soon", r"ttyl", r"signing off", r"signing out", r"logging off", r"take care(?: everyone| all| guys)?", r"stay safe",
    r"(?:have a |enjoy (?:a |your |the ))?(?:good|nice|great|wonderful|lovely|awesome|safe|happy) (?:day|evening|night|weekend|week|one)",
    r"(?:happy|enjoy your) weekend", r"good night", r"alvida", r"khuda hafiz", r"allah hafiz",
    r"phir milenge(?: kal)?", r"phir milte hai(?:n)?", r"kal milte hai(?:n)?", r"milte hai(?:n)? kal", r"baad mein milte hai(?:n)?",
    r"chalta hu", r"chalti hu", r"nikalta hu", r"aavjo(?: badha)?", r"avjo(?: badha)?", r"kale malishu", r"maliye kale", r"fari malishu",
    r"chalo(?: bye)?", r"chaliye", r"tata", r"ciao", r"later",
    # thanks, gratitude & praise synonyms (longer "thanks for <chatter>" patterns MUST precede bare "thanks")
    r"(?:thank(?:s| you)?|grateful)\s+(?:so much\s+|very much\s+|a lot\s+|again\s+)?for\s+(?:(?:joining|attending|coming(?:\s+to)?|having me(?:\s+on)?|participating in)\s+)?(?:(?:today'?s?|tonight'?s?|this|our|the)\s+)?(?:call|meeting|session|standup|update|discussion|your time|listening|coming|joining)(?:\s+(?:today|everyone|all|team|guys))?",
    r"thanks?(?: (?:you|u|a lot|a ton|a bunch|a million|so much|very much|everyone|all|team|guys))*",
    r"thank\s*y+o+u+(?: (?:so much|very much|all|everyone|team|guys))*",
    r"thanku+(?: (?:so much|very much|all|everyone|team|guys))*",
    r"thank (?:you|u)(?: (?:so much|very much|all|everyone|team|guys))*",
    r"thanx", r"thx", r"ty", r"tysm", r"many thanks", r"much obliged", r"much appreciated",
    r"(?:deeply |really |truly )?appreciate(?:d)?(?: it| that| your help| all your help)?",
    r"grateful", r"thankful", r"kudos", r"props", r"hats off", r"cheers",
    r"shukriya(?: (?:bhai|dost|sir|team|sabko|aapka))?", r"(?:bahut (?:bahut )?)?dhanyavaa?d(?: ji)?", r"(?:bahut (?:bahut )?)?dhanyawaa?d(?: ji)?",
    r"(?:khub )?aabhar(?: mitro)?", r"(?:tamaro (?:khub )?)?abhar", r"meherbani", r"aapka shukriya", r"bahut shukriya",
    r"(?:you'?re|you are|ur) welcome", r"my pleasure", r"anytime", r"you bet", r"welcome",
    r"no problem", r"no worries", r"np", r"not a problem", r"don'?t mention it", r"no offense",
    r"koi baat nahi(?:n)?", r"kai vandho nahi", r"vandho nahi", r"just kidding", r"just joking", r"mazak (?:tha|kar raha tha)", r"majak hatu", r"mazaak",
    r"sorry(?: (?:guys|all|yaar|team))?", r"my bad", r"excuse me", r"apologies", r"pardon me", r"happy birthday", r"congrats again",
    r"great (?:job|work|meeting|session|call)(?: (?:everyone|all|team|guys|today))?", r"good (?:job|work|meeting|session|call)(?: (?:everyone|all|team|guys|today))?",
    r"well done(?: (?:everyone|all|team))?", r"nice(?: (?:work|job|one|meeting))?", r"awesome", r"cool", r"amazing", r"perfect",
    r"congrats?", r"congratulations(?: (?:everyone|all|team))?", r"badhai ho", r"bahut (?:badhiya|accha|achha)", r"badhiya",
    r"mast", r"zabardast", r"shabash", r"bahu saru", r"saru(?: che)?", r"saras", r"khub saras",
    # acknowledgements / fillers
    r"ok+", r"okay+", r"okk+", r"alright", r"all right", r"sure", r"yes+", r"yeah+", r"yep", r"yup", r"no", r"nope", r"nah",
    r"right", r"got it", r"understood", r"noted", r"copy that", r"roger that", r"fair enough", r"sounds good", r"fine", r"good", r"great", r"done deal", r"agreed", r"same here",
    r"theek hai", r"thik hai", r"thik che", r"theek che", r"accha", r"achha", r"acha", r"haan(?: ji)?", r"haa+", r"ha ji", r"ji(?: haan)?",
    r"nahi(?:n)?", r"naa?", r"bilkul", r"bhale", r"barabar", r"sahi hai", r"hmm+", r"hm+", r"um+", r"uh+", r"umm+", r"er+", r"ah+", r"oh+",
    r"so", r"well", r"anyway", r"anyways", r"basically", r"actually", r"you know", r"i mean", r"like",
    # meeting meta / chatter
    r"can you hear me", r"am i audible", r"you(?:'re| are) on mute", r"(?:is )?my (?:mic|audio|voice) (?:working|ok|clear)",
    r"mic (?:test|check)", r"testing(?: (?:one two|1 2|mic|audio))?", r"one two three", r"let'?s (?:start|begin|wrap up|end)(?: the meeting)?",
    r"that'?s (?:it|all)(?: (?:from me|for today|from my side))?", r"nothing (?:else|more|much)(?: from (?:me|my side))?", r"no updates?(?: from (?:me|my side))?",
    r"same as yesterday", r"all good(?: here)?", r"over to you", r"your turn", r"next(?: person)?", r"i'?m done",
]
_LAUGH_RE = re.compile(
    r"^(?:(?:ha){2,}h?|(?:he){2,}h?|(?:hi){3,}h?|(?:ho){2,}h?|(?:ha\s+){1,}ha+|(?:he\s+){1,}he+|(?:hi\s+){2,}hi+|"
    r"bwa+(?:ha)+|baha+(?:ha)+|muaha+(?:ha)+|khikhi+(?:khi)?|l+o+l+z?|lmf?ao+|rofl+(?:mao)?|xd+|ha+!+|"
    r"hahaha+|hehehe+|hhaha+|ahahah+|"
    r"(?:ha+|he+)\s+(?:ha+|he+)|"
    r"(?:\(|\[|\*)?\s*(?:laugh(?:s|ter|ing)?(?:\s+out\s+loud)?|chuckles?|chuckling|giggles?|giggling|applause|clapping|music|silence|inaudible|crosstalk|background noise|coughs?|sighs?)\s*(?:\)|\]|\*)?)$",
    re.I,
)
_NATIVE_SOCIAL = [
    "नमस्ते", "नमस्कार", "प्रणाम", "शुभ प्रभात", "शुभ रात्रि", "सुप्रभात", "धन्यवाद", "बहुत धन्यवाद", "बहुत बहुत धन्यवाद",
    "शुक्रिया", "बहुत शुक्रिया", "अलविदा", "फिर मिलेंगे", "कल मिलते हैं", "बाय बाय", "मज़ाक", "हाहा", "हीही",
    "ठीक है", "अच्छा", "हाँ", "हां", "जी", "बधाई", "बहुत बढ़िया", "बढ़िया", "कैसे हो", "कैसे हैं", "क्या हाल है", "माफ़ कीजिए", "सॉरी",
    "નમસ્તે", "નમસ્કાર", "શુભ સવાર", "શુભ રાત્રિ", "આભાર", "ખૂબ આભાર", "ખૂબ ખૂબ આભાર", "તમારો આભાર",
    "ધન્યવાદ", "આવજો", "કાલે મળીશું", "મળીએ કાલે", "કેમ છો", "તમે કેમ છો", "બાય બાય", "મજાક",
    "મજામાં", "સરસ", "ખૂબ સરસ", "બરાબર", "હા", "ઠીક છે", "જય શ્રી કૃષ્ણ", "જય સ્વામિનારાયણ", "હાહા", "હીહી",
]
_SOCIAL_RE = re.compile(r"^(?:" + "|".join(_SOCIAL_PHRASES) + r")$", re.I)
_SOCIAL_TOKEN_RE = re.compile(r"\b(?:" + "|".join(_SOCIAL_PHRASES) + r")\b", re.I)
_ADDRESSEES = r"(?:everyone|everybody|all|team|guys|folks|friends|mates|buddy|sir|madam|ma'?am|boss|bhai|bhaiya|yaar|dost|ji|sab|sabko|badha|badhane|saheb|mitro)"

# ── Task evidence ──────────────────────────────────────────────────────────────
_ACTION_VERBS = (
    "fix", "fixed", "solve", "solved", "build", "built", "deploy", "deployed", "release", "released", "ship", "shipped",
    "test", "tested", "retest", "recheck", "review", "reviewed", "update", "updated", "create", "created", "write", "wrote", "draft", "drafted",
    "send", "sent", "forward", "circulate", "email", "mail", "call", "prepare", "prepared", "complete", "completed", "finish", "finished",
    "implement", "implemented", "design", "designed", "develop", "developed", "code", "refactor", "refactored", "migrate", "migrated",
    "document", "documented", "investigate", "diagnose", "reproduce", "isolate", "debug", "debugged", "resolve", "resolved",
    "submit", "submitted", "share", "shared", "upload", "uploaded", "download", "configure", "configured", "provision", "set up", "setup",
    "install", "installed", "merge", "merged", "check", "checked", "verify", "verified", "validate", "validated", "analyse", "analyze", "audit",
    "research", "schedule", "scheduled", "book", "organise", "organize", "plan", "planned", "follow up", "follow-up", "coordinate", "sync",
    "contact", "reach out", "remind", "notify", "alert", "ping", "chase", "escalate", "assign", "assigned", "handle", "handled", "manage",
    "monitor", "optimise", "optimize", "clean up", "cleanup", "close", "closed", "raise", "file", "approve", "approved", "sign off", "sign",
    "pay", "invoice", "order", "present", "demo", "train", "onboard", "hire", "interview", "backup", "restore", "backfill", "estimate",
    "measure", "report", "publish", "launch", "integrate", "connect", "wire up", "hook up", "add", "remove", "delete", "rename", "move",
    "replace", "upgrade", "patch", "harden", "secure", "encrypt", "translate", "record", "label", "export", "import", "enable", "disable",
    "toggle", "archive", "prune", "restart", "reboot", "push", "pushed", "pull", "pulled", "revert", "hotfix", "rollback", "roll back",
    "scale", "benchmark", "format", "proofread", "finalize", "finalise", "confirm", "renew", "automate", "script",
    "sort out", "look at", "look after", "look into", "pick up", "take up", "take over", "hand over", "pass on",
    "work on", "worked on", "working on", "took care of", "take care of", "wrapped up", "wrap up",
    "circle back", "sync up", "rerun", "re-run", "prioritize", "prioritise", "assign", "reassign", "write up", "clean", "run",
)
_OBLIGATION = re.compile(
    r"\b(?:need(?:s)?\s+(?:to|fixing|testing|review|deployment|updating)|needs?\s+to\s+be|have\s+to(?:\s+be)?|has\s+to(?:\s+be)?|"
    r"had\s+to|must(?:\s+be)?|should(?:\s+be)?|ought\s+to|better|will|'ll|shall|going\s+to|gonna|plan(?:ning)?\s+to|intend(?:ing)?\s+to|"
    r"want\s+to|supposed\s+to|make\s+sure|ensure|make\s+time\s+to|don'?t\s+(?:forget|miss)|remember\s+(?:to|we)|reminder\s+to|"
    r"please|kindly|can\s+(?:you|we|someone)|could\s+(?:you|we|someone)|would\s+you|someone\s+(?:needs?|has)\s+to|let'?s|"
    r"action\s+item|owner|assignee|target|priority\s+is|top\s+priority|next\s+up|on\s+my\s+plate|taking\s+over|take\s+ownership|"
    r"keep\s+an\s+eye\s+on|pending|remaining|left\s+to|yet\s+to|due|deadline|by\s+(?:today|tomorrow|eod|end\s+of\s+(?:day|week|month)|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|next)|asap|urgent(?:ly)?|priority|blocked|blocker|"
    r"waiting\s+(?:for|on|to)|stuck|in\s+progress|ongoing)\b",
    re.I,
)
_HINGLISH_GUJLISH_ACTION = re.compile(
    r"\b(?:kar(?:na|ni|ne|o|do|dena|denge|lena|lo|ke|unga|ungi|enge|vanu|vani|vu|i dejo|i nakho|i lejo|i apjo|jo|shu|shun)|"
    r"kar(?:na|ni|ne|vanu)\s+(?:hai|padega|padegi|hoga|hogi|che|chhe)|kar\s+(?:do|dena|lena|lo|diya|dijiye|lijiye|dejo|nakho|nakhjo)|"
    r"kari\s+(?:dejo|nakhjo|devanu|levanu|apjo|didhu|lidhu|dese)|"
    r"bhej(?:na|ni|ne|o|do|dena|deni|denge|iye)|mokal(?:vanu|vani|vu|i dejo|jo|o)|mokli\s+(?:dejo|dev|didhu)|"
    r"bana(?:na|ni|o|do|dena)|banav(?:vanu|vani|vu|i dejo|jo)|dekh(?:na|ni|o|lo|lena|iye)|jo(?:i lejo|vanu|vu|jo)|"
    r"likh(?:na|ni|o|do|dena)|lakh(?:vanu|vu|jo)|aap(?:vanu|vu|jo|i dejo)|tapas\s+(?:karo|karjo|karvu|karvanu)|"
    r"solve kar|handle kar|manage kar|resolve kar|debug kar|push kar|pull kar|restart kar|reset kar|export kar|share kar|"
    r"check kar|review kar|test kar|fix kar|update kar|deploy kar|complete kar|submit kar|verify kar|taiyar kar|tayyar kar|ready kar|confirm kar|"
    r"chalu\s+(?:hai|che|karo)|ruka\s+hua|atkyu\s+che|atka\s+(?:hai|hua)|baki\s+(?:hai|che)|baaki\s+(?:hai|che)|pending\s+(?:hai|che)|"
    r"lena\s+(?:hai|padega)|dena\s+(?:hai|padega)|levanu\s+che|devanu\s+che|bhulna\s+mat|bhulta\s+nahi|sambhal(?:i lejo|na)|"
    r"kal tak|parso tak|aaj tak|aaje|kale|kaale|jaldi|turant|lagani hai|chalana hai|rakhna hai|bhejni hai|dalna hai)\b",
    re.I,
)
_NATIVE_TASK = re.compile(
    r"(?:करना|करनी|करने|करो|कर दो|कर देना|कर लेना|करके|करेंगे|पड़ेगा|भेज|भेजना|भेजनी|भेजो|भेजेंगे|बनाना|बनानी|बनाओ|बना दो|बनाएंगे|देखना|देखो|ठीक करना|ठीक करनी|सुधार|पूरा|बाकी|अटका|लंबित|कल तक|परसों|तैयार|अपडेट|चेक|टेस्ट|फिक्स|डिप्लॉय|रिपोर्ट|इनवॉइस|बग|टास्क|जांच|समीक्षा|चलाना|लेना|"
    r"કરવાનું|કરવાની|કરવાનો|કરવું|કરજો|કરી દેજો|કરી લેજો|કરી નાખો|મોકલ|મોકલવાનું|મોકલવાનો|મોકલવાની|મોકલો|બનાવ|બનાવવાનું|બનાવો|જોવું|જોઈ લેજો|સુધાર|સુધારવાનું|ઠીક કરવાનું|પૂરું|બાકી|અટકેલું|કાલ સુધી|આજે|તૈયાર|અપડેટ|ચેક|ચકાસ|ચલાવ|ટેસ્ટ|ફિક્સ|ડિપ્લોય|રિપોર્ટ|ઇન્વોઇસ|બગ|ટાસ્ક|આપવાનું|લેવાનું)"
)
_DOMAIN_NOUNS = re.compile(
    r"\b(?:bug|bugs|issue|issues|ticket|api|apis|endpoint|page|screen|ui|ux|feature|module|report|reports|dashboard|deployment|release|build|pipeline|"
    r"test(?:s|ing| case| cases)?|qa|database|db|server|client|clients|customer|invoice|invoices|proposal|document(?:ation)?|docs|spec|design|mockup|"
    r"presentation|deck|slides|meeting|demo|sprint|story|epic|task|tasks|backlog|code|pr|pull request|branch|branches|migration|backup|backups|"
    r"login|payment|payments|auth|security|performance|crash|error|logs|sheet|excel|pdf|email|contract|budget|estimate|data|model|webhook|ssl|redis|queue|"
    r"vendor|order|shipment|audit|training|onboarding|hiring|interview)\b",
    re.I,
)

# ── Professional wording ─────────────────────────────────────────────────────
_FILLERS = re.compile(
    r"\b(?:um+|uh+|umm+|er+|ah+|hmm+|like|basically|actually|literally|you know|i mean|kind of|sort of|"
    r"yaar|bhai|bhaiya|boss|dude|bro|mate|fellas|na|toh|to be honest|tbh|btw|by the way|imo|imho|matlab|"
    r"achha|accha|acha|arey|arre|oye|bas|chalo|ok so|okay so|so yeah|yeah so|right so)\b[,]?",
    re.I,
)
_NATIVE_FILLERS = re.compile(
    r"(?:^|\s)(?:यार|भाई|भैया|अरे|अच्छा|तो|बस|चलो|हाँ तो|मतलब|યાર|ભાઈ|અરે|ચાલો|બસ|હા તો|એટલે)(?=\s|$|[,.!?।])"
)
_SLANG = [
    (r"\b(i)\s+gonna\b", r"\1 am going to"), (r"\b(we|they|you)\s+gonna\b", r"\1 are going to"), (r"\bgonna\b", "going to"),
    (r"\bwanna\b", "want to"), (r"\bgotta\b", "have to"), (r"\blemme\b", "let me"), (r"\bgimme\b", "provide"),
    (r"\bdunno\b", "do not know"), (r"\bkinda\b|\bsorta\b", ""),
    (r"\basap\b", "as soon as possible"), (r"\bpl[sz]e?\b|\bplz\b", "please"), (r"\bu\b", "you"), (r"\bur\b", "your"),
    (r"\bthx\b|\bty\b", "thanks"), (r"\bpls\b", "please"), (r"\bmsg\b", "message"), (r"\beod\b", "end of day"),
    (r"\beow\b", "end of week"), (r"\beom\b", "end of month"), (r"\bfyi\b", "for your information"),
    (r"\bw/\b", "with"), (r"\bb/c\b|\bcoz\b|\bcuz\b", "because"),
]
_PROFANITY = re.compile(
    r"\b(?:damn|dammit|shit|crap|hell|fuck\w*|wtf|bloody|bs|bc|mc|saala|saali|kamina|bakwas|bekar|chutiya\w*|harami|gadha|ullu|bewakoof|બકવાસ|બેકાર|गधा|बकवास|बेकार)\b", re.I)
_HINGLISH_VERB_MAP = [
    # object … <verb-stem> <helper>  →  "<Verb> object"
    (r"fix", "Fix"), (r"solve", "Resolve"), (r"resolve", "Resolve"), (r"handle", "Handle"), (r"manage", "Manage"),
    (r"debug", "Debug"), (r"check", "Check"), (r"review", "Review"), (r"test", "Test"), (r"update", "Update"),
    (r"deploy", "Deploy"), (r"push", "Push"), (r"pull", "Pull"), (r"restart", "Restart"),
    (r"complete", "Complete"), (r"submit", "Submit"), (r"finish", "Finish"), (r"upload", "Upload"), (r"export", "Export"),
    (r"share", "Share"), (r"forward", "Forward"), (r"merge", "Merge"), (r"verify", "Verify"), (r"confirm", "Confirm"),
    (r"finalize|finalise", "Finalize"), (r"schedule", "Schedule"), (r"setup|set up", "Set up"),
    (r"call", "Call"), (r"email|mail", "Email"), (r"prepare", "Prepare"), (r"ready", "Prepare"), (r"design", "Design"),
    (r"notify|inform", "Notify"),
]
_HELPER = r"(?:kar(?:na|ni|ne|o|do|dena|lena|lo|ke|vanu|vani|vu|jo|i dejo|i nakho|i lejo)?(?:\s+(?:hai|hain|padega|padegi|hoga|hogi|che|chhe|dejo|dena|lena))?|karna hai|karni hai|karvanu(?:\s+che)?|kari dejo|kari nakho)"
_HINGLISH_NATIVE_VERBS = [
    (r"bhej(?:na|ni|ne|o|do|dena|denge)?(?:\s+(?:hai|padega|hoga|hogi))?", "Send"), (r"mokal(?:vanu|vani|vu|i dejo|jo|o)(?:\s+che)?|mokli dejo|moklo", "Send"),
    (r"bana(?:na|ni|o|do|dena)?(?:\s+(?:hai|padega))?", "Create"), (r"banav(?:vanu|vani|vu|i dejo|jo)(?:\s+che)?", "Create"),
    (r"dekh(?:na|ni|o|lo|lena)?(?:\s+(?:hai|padega))?", "Review"), (r"jo(?:i lejo|vanu|vu|jo)(?:\s+che)?|tapas kar(?:o|jo|vanu)", "Review"),
    (r"(?:poora|pura) kar(?:na|ni|o|do|dena)?(?:\s+hai)?|puru kar(?:vanu|jo|i dejo)|khatam kar(?:na|o|do)", "Complete"),
    (r"theek kar(?:na|ni|o|do|dena)?(?:\s+hai)?|sudhar(?:na|o|vanu|vu)", "Fix"),
    (r"likh(?:na|ni|o|do|dena)?(?:\s+(?:hai|padega))?|lakh(?:vanu|vu|jo)(?:\s+che)?", "Write"),
    (r"taiyar kar(?:na|ni|o|do|dena)?(?:\s+hai)?", "Prepare"),
]
_DEADLINE_WORDS = [
    (r"\bkal tak\b|\bkale sudhi\b", "by tomorrow"), (r"\bparso tak\b", "in two days"), (r"\baaj tak\b|\baaje\b", "by today"),
    (r"\bjaldi\b|\bturant\b|\bjaldi se\b", "urgently"),
]


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFC", text or "").strip()
    t = re.sub(r"[\"“”‘’]", "'", t)
    return re.sub(r"\s+", " ", t)


def _strip_punct(text: str) -> str:
    text = re.sub(r"(?<=\w)'(?=\w)", "", text)          # "that's" → "thats" (patterns accept both)
    return re.sub(r"[\s,.;:!?…'\-–—()\[\]]+", " ", text).strip().lower()


def is_laughter(text: str) -> bool:
    t = _strip_punct(_norm(text))
    if not t:
        return False
    if _LAUGH_RE.match(t):
        return True
    parts = t.split()
    return all(_LAUGH_RE.match(p) for p in parts)


def is_social_or_noise(text: str) -> bool:
    """True for greetings, farewells, thanks, praise, small talk, acknowledgements, laughter and fillers."""
    raw = _norm(text)
    if not raw:
        return True
    if is_laughter(raw):
        return True
    t = _strip_punct(raw)
    if not t or len(t) < 2:
        return True
    if any(n in raw for n in _NATIVE_SOCIAL):
        native_rest = raw
        for n in sorted(_NATIVE_SOCIAL, key=len, reverse=True):
            native_rest = native_rest.replace(n, " ")
        if not _strip_punct(native_rest) and not _NATIVE_TASK.search(raw):
            return True
    # whole clause is a social phrase, optionally addressed ("thanks everyone", "bye bhai", "hi team")
    if _SOCIAL_RE.match(t) or re.match(rf"^(?:{'|'.join(_SOCIAL_PHRASES)})(?:\s+{_ADDRESSEES})+$", t, re.I):
        return True
    # strip every social token + addressees + laughter; if nothing task-like remains, it's chatter
    rest = _SOCIAL_TOKEN_RE.sub(" ", t)
    rest = re.sub(rf"\b{_ADDRESSEES}\b", " ", rest, flags=re.I)
    rest = " ".join(w for w in rest.split() if not _LAUGH_RE.match(w))
    if not rest.strip():
        return True
    content = [w for w in rest.split() if len(w) > 2]
    if len(content) == 0:
        return not _NATIVE_TASK.search(raw)
    return False


_DANGLING_MODAL = re.compile(
    r"^(?:[a-z]+\s+){0,2}(?:will|shall|can|could|would|must|should|ought\s+to|need(?:s)?\s+to|have\s+to|has\s+to|going\s+to|plan(?:ning)?\s+to)$",
    re.I,
)


def has_task_signal(text: str) -> bool:
    t = _norm(text)
    low = t.lower().strip(" .,!?;:")
    if not low or _DANGLING_MODAL.match(low):
        return False
    if _OBLIGATION.search(low) or _HINGLISH_GUJLISH_ACTION.search(low) or _NATIVE_TASK.search(t):
        return True
    for v in _ACTION_VERBS:
        if re.search(rf"\b{re.escape(v)}\b", low):
            return True
    # Detect conversational work deliverables across EN + Hinglish + Gujlish even with softer phrasing
    if _DOMAIN_NOUNS.search(low) and re.search(
        r"\b(?:is|are|was|were|has|have|had|got|get|gets|remains|stays|needs|for|from|on|in|to|by|"
        r"hai|hain|che|chhe|baki|baaki|atka|atkyu|ruka|kar|kal|kale|aaj|aaje|ko|ne|ka|ki|ke|nu|ni)\b",
        low,
    ):
        return True
    return False


def is_genuine_task(text: str) -> bool:
    """A clause becomes a task only if it is not social chatter AND carries real task evidence."""
    return not is_social_or_noise(text) and has_task_signal(text)


def strip_social_prefix(text: str) -> str:
    """'Hi team, thanks — please fix the login bug' → 'please fix the login bug'."""
    s = _norm(text)
    if is_social_or_noise(s):
        return ""
    for _ in range(6):
        prev = s
        m = re.match(rf"^(?:{'|'.join(_SOCIAL_PHRASES)})(?:\s+{_ADDRESSEES})*[\s,.;:!?–—-]+", s, re.I)
        if m and s[m.end():].strip():
            s = s[m.end():].strip()
        words = s.split()
        if words and is_laughter(words[0]) and len(words) > 1:
            s = " ".join(words[1:])
        if s == prev:
            break
    return s


def strip_social_suffix(text: str) -> str:
    """'fix the login bug, thanks everyone haha' → 'fix the login bug'."""
    s = _norm(text)
    for _ in range(6):
        prev = s
        m = re.search(rf"[\s,.;:!?–—-]+(?:{'|'.join(_SOCIAL_PHRASES)})(?:\s+{_ADDRESSEES})*[\s.!?]*$", s, re.I)
        if m and s[:m.start()].strip():
            s = s[:m.start()].strip()
        words = s.split()
        if words and is_laughter(words[-1]) and len(words) > 1:
            s = " ".join(words[:-1])
        if s == prev:
            break
    return s


def _rewrite_hinglish(s: str) -> str:
    low = s.lower()
    lead_time = ""
    tm = re.match(r"^(kal tak|kale sudhi|parso tak|aaj tak|aaje|kale|tomorrow|today)\s+(?P<body>.+)$", low, re.I)
    if tm and len(tm.group("body").split()) >= 2:
        lead_time = tm.group(1)
        low = tm.group("body").strip()
    for stem, verb in _HINGLISH_VERB_MAP:
        m = re.match(rf"^(?P<obj>.+?)\s+(?:ko\s+|ne\s+|nu\s+|ne\s+)?(?:{stem})\s+{_HELPER}\b(?P<rest>.*)$", low, re.I)
        if m and m.group("obj").strip():
            tail = (m.group("rest") or "").strip()
            t_part = f" {lead_time}" if lead_time and lead_time not in tail else ""
            r_part = f" {tail}" if tail else ""
            return f"{verb} {m.group('obj').strip()}{t_part}{r_part}"
    for pat, verb in _HINGLISH_NATIVE_VERBS:
        m = re.match(rf"^(?P<obj>.+?)\s+(?:{pat})\b(?P<rest>.*)$", low, re.I)
        if m and m.group("obj").strip():
            tail = (m.group("rest") or "").strip()
            t_part = f" {lead_time}" if lead_time and lead_time not in tail else ""
            r_part = f" {tail}" if tail else ""
            return f"{verb} {m.group('obj').strip()}{t_part}{r_part}"
    return s


_REQUEST_PREFIX = re.compile(
    r"^(?:please|kindly|can you(?: please)?|could you(?: please)?|would you(?: please)?|will you|make sure to|"
    r"remember to|don'?t forget to|let'?s|(?:i|we)(?: really)? (?:will|'ll|shall|am going to|are going to|need to|have to|must|should|"
    r"plan to|want to|would like to|intend to)|(?:you|he|she|they)(?: will| need to| have to| must| should))\s+",
    re.I,
)
_GENERIC_HELPER = re.compile(r"^(?P<obj>.+?)\s+(?:karvanu|karvani|karna|karni|kar(?:o|do|dena|jo)|kari dejo)(?:\s+(?:che|chhe|hai|padega|hoga))?$", re.I)


_NATIVE_TO_ENGLISH = [
    # Native Devanagari Hindi & Gujarati work terms -> clean Romanized/English for formal business phrasing
    ("लॉगिन", "login"), ("लॉग इन", "login"), ("લોગિન", "login"), ("લોગ ઇન", "login"),
    ("बग", "bug"), ("બગ", "bug"),
    ("रिपोर्ट", "report"), ("રિપોર્ટ", "report"),
    ("इनवॉइस", "invoice"), ("ઇન્વોઇસ", "invoice"),
    ("क्लाइंट", "client"), ("ક્લાયન્ટ", "client"), ("ક્લાઇન્ટ", "client"),
    ("डेटाबेस", "database"), ("ડેટાબેઝ", "database"),
    ("बैकअप", "backup"), ("બેકઅપ", "backup"),
    ("डिप्लॉयमेंट", "deployment"), ("डिप्लॉय", "deploy"), ("ડિપ્લોયમેન્ટ", "deployment"), ("ડિપ્લોય", "deploy"),
    ("टेस्ट केस", "test cases"), ("टेस्टिंग", "testing"), ("टेस्ट", "test"),
    ("ટેસ્ટ કેસ", "test cases"), ("ટેસ્ટિંગ", "testing"), ("ટેસ્ટ", "test"),
    ("सर्वर", "server"), ("સર્વર", "server"),
    ("लॉग्स", "logs"), ("લોગ્સ", "logs"),
    ("बिल्ड", "build"), ("બિલ્ડ", "build"),
    ("एपीआई", "API"), ("એપીઆઈ", "API"),
    ("टास्क", "task"), ("ટાસ્ક", "task"),
    ("डैशबोर्ड", "dashboard"), ("ડેશબોર્ડ", "dashboard"),
    ("कल तक", "kal tak"), ("परसों तक", "parso tak"), ("आज तक", "aaj tak"), ("आज", "aaj"), ("कल", "kal"),
    ("કાલ સુધી", "kale sudhi"), ("આજે", "aaje"), ("કાલે", "kale"),
    ("भेजनी है", "bhejni hai"), ("भेजना है", "bhejna hai"), ("भेजना", "bhejna"), ("भेज दो", "bhej do"), ("भेजो", "bhejo"),
    ("મોકલવાનો છે", "mokalvanu che"), ("મોકલવાની છે", "mokalvanu che"), ("મોકલવાનું છે", "mokalvanu che"), ("મોકલી દેજો", "mokli dejo"), ("મોકલો", "moklo"),
    ("ठीक करना पड़ेगा", "fix karna hai"), ("ठीक करना है", "fix karna hai"), ("ठीक करनी है", "fix karna hai"), ("सुधारना है", "fix karna hai"),
    ("સુધારવાનો છે", "fix karvanu che"), ("સુધારવાનું છે", "fix karvanu che"), ("ઠીક કરવાનું છે", "fix karvanu che"),
    ("बनाना है", "banana hai"), ("बनानी है", "banana hai"), ("तैयार करना है", "taiyar karna hai"),
    ("બનાવવાનું છે", "banavvanu che"), ("તૈયાર કરવાનું છે", "taiyar karvanu che"), ("તૈયાર કરી દેજો", "taiyar kari dejo"),
    ("चलाना है", "run karna hai"), ("ચલાવવાના બાકી છે", "run karvanu che"), ("ચલાવવાનું છે", "run karvanu che"),
    ("चकासવાનું છે", "check karvanu che"), ("चेक करना है", "check karna hai"), ("फिक्स करना है", "fix karna hai"),
    ("करना पड़ेगा", "karna hai"), ("करना है", "karna hai"), ("करनी है", "karna hai"), ("बाकी है", "karna hai"),
    ("કરવાનું છે", "karvanu che"), ("કરવાનો છે", "karvanu che"), ("બાકી છે", "karvanu che"),
    ("को ", "ko "), ("का ", "ka "), ("की ", "ki "), ("के ", "ke "), ("ને ", "ne "), ("નું ", "nu "),
]


def _translate_native_work_terms(s: str) -> str:
    if not any("\u0900" <= ch <= "\u097f" or "\u0a80" <= ch <= "\u0aff" for ch in s):
        return s
    out = s
    for src, rep in _NATIVE_TO_ENGLISH:
        out = out.replace(src, rep)
    return re.sub(r"\s+", " ", out).strip()


def professionalize(text: str, max_len: int = 120, imperative: bool = False) -> str:
    """Clean wording for task titles and summaries across EN/HI/GU/Hinglish/Gujlish:
    removes social chatter, fillers, slang, profanity, normalizes word order, and capitalises."""
    s = strip_social_suffix(strip_social_prefix(text))
    s = _PROFANITY.sub("", s)
    s = _NATIVE_FILLERS.sub(" ", s)
    s = _translate_native_work_terms(s)
    for pat, rep in _SLANG:
        s = re.sub(pat, rep, s, flags=re.I)
    s = _FILLERS.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,.;:-–—।")
    s = _rewrite_hinglish(s)
    for pat, rep in _DEADLINE_WORDS:
        s = re.sub(pat, rep, s, flags=re.I)
    m = _GENERIC_HELPER.match(s)
    if m:
        s = "Complete " + m.group("obj")
    s = re.sub(r"\s+(?:ka|ki|ke|nu|ni|no|na)\s+(?=\w)", " ", s, flags=re.I)  # Hindi/Gujarati possessives
    if imperative:
        for _ in range(3):
            s = _REQUEST_PREFIX.sub("", s).strip()
        s = s.rstrip("?").strip()
        for pat, rep in _SLANG:
            s = re.sub(pat, rep, s, flags=re.I)
    # drop leftover Hindi/Gujarati helper words that carry no meaning in English
    s = re.sub(r"\b(?:hai|hain|che|chhe|hoga|hogi|padega|padegi|dena|dejo|lena|lejo|ko|ne|nu|ka|ki|ke)\b\s*$", "", s, flags=re.I)
    s = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", s)).strip(" ,.;:-–—।")
    s = re.sub(r"!+", ".", s)
    if not s:
        return ""
    s = s[0].upper() + s[1:]
    return s[:max_len].rstrip()
