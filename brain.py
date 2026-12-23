"""The 'reading' part of the hotel autopilot: turns plain English into decisions.

  parse_comment(text)        booking comment  -> room constraints
  classify_message(text...)  guest message    -> topics, escalate, repair, reply text
  parse_notice(text, now)    manager notice   -> rooms to vacate/clean, deadline, until

Rule based on purpose: instant, free, predictable, and easy to explain or extend.
"""
import re

ALL_ROOMS = [f"{f}0{n}" for f in range(1, 5) for n in range(1, 6)]
ORD = {"ground": 1, "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4,
       "top": 4, "highest": 4, "lowest": 1, "bottom": 1}
NUMW = {"one": 1, "an": 1, "a": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "half": 0.5}


def to_min(v):
    """'14:40', '2026-01-01T14:40:00' or minutes -> minutes since midnight."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().lower().replace("a.m.", "am").replace("p.m.", "pm")
    m = re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?\s*(am|pm)?", s) or \
        re.search(r"\b(\d{1,2})[.h](\d{2})\s*(am|pm)?(?![\d.])", s)
    if m:
        h, mi, ap = int(m[1]), int(m[2]), m[3]
    else:
        m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", s)
        if m:
            h, mi, ap = int(m[1]), 0, m[2]
        else:
            m = re.fullmatch(r"([01]\d|2[0-3])([0-5]\d)", s)
            if m:
                h, mi, ap = int(m[1]), int(m[2]), None
            elif "noon" in s or "midday" in s:
                return 12 * 60
            elif "midnight" in s:
                return 24 * 60
            else:
                return None
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h * 60 + mi if h < 25 and mi < 60 else None


def hhmm(m):
    return "--:--" if m is None else f"{int(m) // 60:02d}:{int(m) % 60:02d}"


# ---------------------------------------------------------------- comments
NEG_BEFORE = re.compile(r"\b(not|no|never|avoid|anything but|except|don'?t|do not|rather not|other than|"
                        r"instead of|stay away from|keep (?:me|us) (?:off|away))\b[^.;!?]*$")
MOBILITY = re.compile(
    r"wheel ?chair|walker\b|walking (?:stick|frame|aid)|zimmer|crutch|\bcane\b|mobility|"
    r"(?:can'?t|cannot|can not|unable to|struggles? to|hard to|difficult to) (?:\w+ ){0,2}(?:climb|manage|do|use|take|walk)|"
    r"(?:trouble|difficulty|problems?|struggles?) with (?:the )?(?:stairs|steps)|no (?:stairs|steps)|"
    r"avoid(?:ing)? (?:the )?(?:stairs|steps|lift|elevator)|stairs are|step[- ]?free|accessib|disab|"
    r"bad (?:knee|hip|back|leg)|knee (?:surgery|operation|replacement|injury)|hip (?:surgery|operation|replacement)|"
    r"broken (?:leg|ankle|foot)|pram|pushchair|stroller|buggy|"
    r"(?:near|close to|next to|by) (?:the )?(?:entrance|reception|lobby|exit|front door)|"
    r"ground[- ]level|street[- ]level|(?:afraid|scared|terrified|fear) of (?:the )?(?:lifts?|elevators?)|claustrophob")
HIGH = re.compile(r"\bhigh(?:er)? (?:floor|up)|upper floor|as high as|up high|(?:nice|good|great|best|city|sea) view|"
                  r"with a view|away from (?:the )?street|above (?:the )?street")
LOW = re.compile(r"\blow(?:er)? floor|(?:afraid|scared|terrified|fear) of heights|vertigo|not (?:too |very )?high|"
                 r"low down|close to the ground|near the ground")
NO_PREF = re.compile(r"(?:don'?t|do not|doesn'?t|does not|wouldn'?t) (?:really )?(?:mind|care) (?:where|which|what)|no (?:real |particular |special )?preference|"
                     r"any (?:floor|room) (?:is|will|would|works)|anywhere (?:is|will|would|works)|(?:doesn'?t|does not) matter (?:where|which)|"
                     r"not fussy|not bothered|happy (?:with|on) any|wherever (?:is|you|suits)|no special (?:requests|requirements|needs)")
LOW_HALF = re.compile(r"(?:two|2) (?:lowest|bottom|lower) floors|(?:lowest|bottom|lower) (?:two|2) floors|(?:bottom|lower) half|"
                      r"first (?:two|2) floors|floors? (?:1|one) (?:or|and|&) (?:2|two)|first or second floor|(?:panics?|dizzy|scared|afraid) when \w+ looks? down")
HIGH_HALF = re.compile(r"(?:two|2) (?:highest|top|upper) floors|(?:highest|top|upper) (?:two|2) floors|(?:top|upper) half|"
                       r"last (?:two|2) floors|floors? (?:3|three) (?:or|and|&) (?:4|four)|third or fourth floor")
TOGETHER = re.compile(r"next to|adjacent|adjoining|connecting|interconnect|same floor|together|beside|"
                      r"neighbou?ring|next door|close to (?:my|our|the)|near (?:my|our|the)|alongside|side by side")
BIGGER = re.compile(r"\bbigger|larger|more space|more room|spacious|extra (?:bed|space|room)|upgrade|roomy|"
                    r"room for (?:a |the )?(?:cot|crib)|largest|biggest")


def parse_comment(text):
    c = {"floors": None, "not_floors": set(), "room": None, "not_rooms": set(), "min_rank": 0, "min_up": False,
         "prefer": None, "together": False}
    t = (text or "").lower().strip()
    if not t:
        return c

    def negated(pos):
        return bool(NEG_BEFORE.search(t[max(0, pos - 40):pos]))

    t = t.replace("’", "'")
    t = re.sub(r"\b(?:levels|storeys|stories)\b", "floors", t)
    t = re.sub(r"\b(?:level|storey)\b", "floor", t)
    # "we don't mind where we are" -> the guest has no room wish at all
    if NO_PREF.search(t):
        return c
    # "one of the two lowest floors", "top half of the building"
    for pat, floors, pref in ((LOW_HALF, (1, 2), "low"), (HIGH_HALF, (3, 4), "high")):
        m = pat.search(t)
        if m:
            if negated(m.start()):
                floors, pref = ((3, 4), "high") if pref == "low" else ((1, 2), "low")
            c["floors"] = set(floors) if c["floors"] is None else (c["floors"] & set(floors) or set(floors))
            c["prefer"] = pref
            t = t[:m.start()] + " " + t[m.end():]

    def require(floors):
        c["floors"] = set(floors) if c["floors"] is None else (c["floors"] & set(floors) or set(floors))

    # specific rooms
    for m in re.finditer(r"\b([1-4]0[1-5])\b", t):
        if negated(m.start()):
            c["not_rooms"].add(m[1])
        elif not c["room"]:
            c["room"] = m[1]
    # explicit floors: "floor 3", "3rd floor", "top floor", "ground floor"
    for m in re.finditer(r"\bfloors?\s*(?:number\s*|no\.?\s*)?([1-4])\b|\b([1-4])(?:st|nd|rd|th)?\s+floor|"
                         r"\b(ground|first|second|third|fourth|top|highest|lowest|bottom)[- ]+floor", t):
        f = int(m[1] or m[2]) if (m[1] or m[2]) else ORD[m[3]]
        after = t[m.end():m.end() + 22]
        before = t[max(0, m.start() - 22):m.start()]
        wide = t[max(0, m.start() - 45):m.start()]
        if re.search(r"(?:nothing|not|no|never|n't)\s+(?:\w+\s+){0,3}(?:above|higher than|over|beyond|past)\s*(?:the\s*)?$", wide):
            require(range(1, f + 1))
            c["prefer"] = c["prefer"] or "low"
        elif re.search(r"(?:nothing|not|no|never|n't)\s+(?:\w+\s+){0,3}(?:below|lower than|under|beneath)\s*(?:the\s*)?$", wide):
            require(range(f, 5))
            c["prefer"] = c["prefer"] or "high"
        elif negated(m.start()):
            c["not_floors"].add(f)
        elif re.search(r"^\s*(?:or|and)\s+(?:higher|above|up)", after) or re.search(r"(?:at least|from)\s*(?:the\s*)?$", before):
            require(range(f, 5))
            c["prefer"] = c["prefer"] or "high"
        elif re.search(r"^\s*(?:or|and)\s+(?:lower|below|down)", after) or re.search(r"(?:at most|up to|no higher than)\s*(?:the\s*)?$", before):
            require(range(1, f + 1))
            c["prefer"] = c["prefer"] or "low"
        elif re.search(r"(?:above|higher than|over)\s*(?:the\s*)?$", before):
            require(range(f + 1, 5))
        elif re.search(r"(?:below|lower than|under)\s*(?:the\s*)?$", before):
            require(range(1, f))
        else:
            require([f])
    m = MOBILITY.search(t)
    if m and not negated(m.start()):
        require([1])
    m = HIGH.search(t)
    if m and not negated(m.start()) and not (c["floors"] and len(c["floors"]) == 1):
        require([3, 4])
        c["prefer"] = "high"
    m = LOW.search(t)
    if m and not (c["floors"] and len(c["floors"]) == 1):
        require([1, 2])
        c["prefer"] = "low"
    if re.search(r"quiet|peaceful|light sleeper|sleep(?:s)? lightly|calm", t) and not c["prefer"]:
        c["prefer"] = "high"       # soft: top floors have no one walking overhead
    # room size
    m = re.search(r"family (?:room|suite)", t)
    if m and not negated(m.start()):
        c["min_rank"] = 2
    m = re.search(r"\bdouble (?:room|bed)|\btwin\b|two beds|2 beds|\bking\b|\bqueen\b", t)
    if m and not negated(m.start()):
        c["min_rank"] = max(c["min_rank"], 1)
    m = BIGGER.search(t)
    if m and not negated(m.start()):
        c["min_up"] = True
    if TOGETHER.search(t):
        c["together"] = True
    c["not_floors"] -= (c["floors"] or set()) if c["floors"] and len(c["floors"]) == 1 else set()
    return c


# ---------------------------------------------------------------- messages
REFUND = re.compile(
    r"refund|money back|my money|our money|reimburs|compensat|discount|charge ?back|"
    r"(?:not|n't|refuse to|will not) (?:going to )?pay|free night|night (?:for )?free|waive|deduct|"
    r"(?:reduce|lower|cut|knock|take) .{0,25}(?:bill|price|rate|charge|invoice|off)|"
    r"pay(?:ing)? (?:less|nothing|half|full price)|price reduction|credit (?:me|us|my|to my)|"
    r"give (?:me|us) (?:something|some money) back|(?:over|double)[- ]?charged|charged (?:me |us )?twice|"
    r"cancel (?:the|my|this) (?:charge|payment)|want (?:it|this) (?:for )?free|partial|"
    r"pay(?:ing)? for (?:this|that|a room)")
SAFETY = re.compile(
    r"smoke\b|smoking from|\bfire\b|on fire|flames?|burning|burnt? smell|smell(?:s)? (?:of )?(?:gas|burn|smoke)|\bgas\b|"
    r"sparks?\b|sparking|electric(?:al)? shock|shock(?:ed)? (?:me|my|when)|got a shock|exposed wir|bare wir|live wir|"
    r"wires? (?:are |is )?(?:hanging|sticking|exposed|showing)|flood|carbon monoxide|"
    r"injur|\bhurt|bleed|blood|\bfell\b|fallen|slipp|tripped|broken glass|shattered|glass (?:on|all over|everywhere)|"
    r"allerg|can'?t breathe|cannot breathe|breathing|chest pain|unconscious|faint|collapsed|ambulance|emergency|"
    r"danger|unsafe|not safe|hazard|trapped|locked in|stuck in (?:the )?(?:lift|elevator|bathroom|room)|"
    r"intruder|stranger|someone (?:is |was )?(?:trying|tried) to|break[- ]?in|broke in|threat|attack|weapon|"
    r"violent|fight|mould|mold|scald|burn(?:ed|t)? (?:my|me|his|her)|cut (?:my|his|her|their)|"
    r"loose (?:railing|rail|balcony|wire|tile)|railing|ceiling .{0,20}(?:fall|collaps|crack|sag|drip)|"
    r"medical|seizure|choking|chok(?:ed|e)\b|drown|overheat|electrocut|"
    r"water .{0,40}(?:socket|electr|outlet|light|plug|wir)|(?:socket|outlet|plug|wir\w*|cable) .{0,30}(?:water|wet|hot|melt|burn)|"
    r"melting|very hot to touch|\bsick\b|\bill\b|vomit|poison|doctor|hospital|first aid|"
    r"window .{0,30}(?:won'?t|doesn'?t|does not|cannot|can'?t) (?:close|lock|shut).{0,60}(?:child|kid|toddler|baby)|"
    r"(?:child|kid|toddler|baby|son|daughter) .{0,60}(?:window|balcony|fall)|smoke (?:alarm|detector)|fire alarm|alarm (?:is )?going off")
FAULT = re.compile(
    r"broken|broke\b|not working|n'?t work|does not work|stopped working|out of order|faulty|defective|"
    r"leak|drip|clogged|blocked|overflow|no (?:hot )?water|no heating|no power|no electricity|no light|"
    r"flicker|cracked|damaged|stuck|jammed|"
    r"(?:won'?t|will not|doesn'?t|does not|isn'?t|is not|not|can'?t|cannot) (?:\w+ )?(?:turn|flush|open|close|lock|unlock|start|heat|cool|drain|switch|charge|shut|light|stay)|"
    r"(?:too|very|so|freezing) (?:cold|hot|warm)|freezing|boiling hot|only cold|keeps (?:tripping|turning|cutting|beeping)|"
    r"fell off|came off|come off|hanging off|loose\b|dead\b|sparks?\b|sparking|smoke from|smoking|"
    r"burning|burnt|scorch|melt|overheat|hot to (?:the )?touch|exposed|bare wire|short[- ]circuit|tripp(?:ed|ing)|"
    r"smell(?:s)? (?:of |like )?gas|gas (?:smell|leak)|"
    r"needs? (?:fixing|repair|to be (?:fixed|repaired))|fix (?:it|the|this|my)|repair|"
    r"(?:water|toilet) (?:is )?(?:running|everywhere)|won'?t stop|making a (?:strange|weird|loud|buzzing)|buzzing|rattl")
THING = re.compile(
    r"\bac\b|a/c|air[- ]?con|heating|heater|radiator|thermostat|shower|toilet|\btap\b|faucet|sink|basin|bath|drain|"
    r"light|lamp|bulb|\btv\b|television|remote|fridge|minibar|kettle|socket|outlet|plug|lock\b|key ?card|door|window|"
    r"curtain|blind|bed\b|mattress|wardrobe|safe\b|hair ?dryer|wifi|wi-fi|internet|phone|boiler|fan\b|pipe|ceiling|"
    r"balcony|handle|switch|fuse|power|electric")
DIRTY = re.compile(r"dirty|filthy|stain|not (?:been )?cleaned|wasn'?t cleaned|unclean|hair in|dusty|smell|stinks|"
                   r"bugs?\b|bed ?bugs|cockroach|insects?|ants\b|mouse|mice|\brat\b|no towels|missing towels|no (?:toilet paper|soap|sheets|pillows)")
NOISE = re.compile(r"nois|loud|keep (?:it|the noise|things) down|quiet(?:en)? down|turn (?:it|the music|the tv) down|music|party|partying|shouting|yelling|screaming|banging|thumping|stomping|"
                   r"(?:can'?t|cannot|couldn'?t|unable to) (?:get any |get to )?sleep|keep(?:ing|s)? (?:me|us) (?:awake|up)|"
                   r"barking|drilling|snoring|racket|disturb|woke (?:me|us)|wak(?:ing|es) (?:me|us)|rowdy|tv (?:is )?(?:so |too )?loud")
LATE = re.compile(r"late arrival|arriv\w* (?:\w+ ){0,3}late|(?:be|running|am|are|is|we'?re|i'?m|get there|get in) (?:\w+ ){0,2}late|"
                  r"delay|late check[- ]?in|check(?:ing)? in late|after midnight|stuck in traffic|traffic|missed (?:my|our|the)|"
                  r"(?:hold|keep|save) (?:my|our|the) (?:room|booking|reservation)|later than (?:planned|expected|booked)|"
                  r"won'?t (?:make it|arrive|be there) (?:until|before|by)|not (?:arrive|be there) (?:until|before)|"
                  r"behind schedule|land(?:s|ing)? (?:late|at)|(?:tonight|this evening) (?:after|around)")
EARLY = re.compile(r"early check[- ]?in|check(?:ing)?[- ]in (?:\w+ ){0,2}earl|arriv\w* (?:\w+ ){0,3}earl|early arrival|"
                   r"(?:be|get|come|am|are|is) (?:there |in )?(?:\w+ )?earl(?:y|ier)|earlier than|ahead of schedule|"
                   r"before (?:the )?(?:check[- ]?in|official|standard|usual|normal)|"
                   r"room (?:be |is |to be )?ready (?:earl|before|by|sooner|in the morning)|"
                   r"(?:get|go|access|have) (?:in ?to )?(?:the|my|our) room (?:earl|before|sooner)|"
                   r"(?:drop|leave|store) (?:off )?(?:my|our|the) (?:bags|luggage|suitcases)|early flight|landing early|"
                   r"sooner than")
LOST = re.compile(r"\blost\b|left (?:\w+ ){0,4}(?:behind|in (?:the|my|our) (?:room|bathroom|wardrobe|safe|lobby|restaurant))|"
                  r"left (?:my|our|a|an) |forgot (?:my|our|to take|a)|forgotten|missing (?:my|a|an|since)|is missing|"
                  r"(?:can'?t|cannot|couldn'?t) find|misplaced|lost (?:and|&) found|lost property|"
                  r"(?:has|did|have) (?:anyone|anybody|someone|you|housekeeping|the cleaner) (?:found|seen|find|see|handed)|"
                  r"handed in|turned in|went missing|disappeared|stolen|\bfound (?:a|an|some)")
INFO = re.compile(r"what time|when (?:is|does|do|can)|where (?:is|are|can|do)|how (?:do|can|much|far|long|late)|"
                  r"do you (?:have|offer|provide|serve|allow)|is there|are there|can (?:i|we) (?:get|have|use|bring|park|book|order)|"
                  r"could you (?:tell|let me know|recommend)|wi-?fi password|breakfast|parking|gym|pool|spa\b|"
                  r"check[- ]?out time|opening hours|shuttle|pets?\b|recommend|restaurant|taxi|laundry|room service|"
                  r"is it possible|would it be possible|may i|which\b")
ARRIVE = re.compile(r"arriv|get there|be there|check(?:ing)?[- ]?in|land|get in\b|reach|turn up|come (?:in|by)")


# Guests also write in Spanish, French, German, Italian and Portuguese.
X_FAULT = re.compile(
    r"no funcionan?|\brot[oa]s?\b|averiad|estropead|gotea|\bfuga\b|atascad|no hay (?:agua|luz)|arregl|reparar|no sale|sale (?:muy )?poca|"
    r"ne fonctionn|ne marche|cass[ée]|en panne|\bfuit\b|fuite|bouch[ée]|r[ée]parer|"
    r"funktioniert nicht|funktionieren nicht|geht nicht|kaputt|defekt|tropft|undicht|verstopft|reparier|"
    r"non funzion|\brott[oa]\b|guast|\bperde\b|riparar|"
    r"n[ãa]o funciona|quebrad|avariad|vazando|vazamento|consert")
X_THING = re.compile(
    r"ducha|grifo|inodoro|v[áa]ter|aire acondicionado|calefacci|\bluz\b|televis|puerta|ventana|nevera|enchufe|cerradura|\bcama\b|ba[ñn]o|agua|"
    r"douche|robinet|toilettes?|climatis|chauffage|lumi[èe]re|t[ée]l[ée]|\bporte\b|fen[êe]tre|frigo|\bprise\b|serrure|\beau\b|"
    r"dusche|wasserhahn|klimaanlage|heizung|\blicht\b|fernseher|\bt[üu]r\b|fenster|k[üu]hlschrank|steckdose|schloss|\bbett\b|wasser|"
    r"doccia|rubinetto|bagno|aria condizionata|riscaldamento|\bluce\b|finestra|\bpresa\b|serratura|\bletto\b|acqua|"
    r"chuveiro|torneira|ar condicionado|[áa]gua")
X_DIRTY = re.compile(r"\bsuci[oa]s?\b|schmutzig|dreckig|\bsporc[oa]\b|\bsuj[oa]\b|cucaracha|cafard|kakerlake|scarafagg|"
                     r"huele mal|mal olor|sent mauvais|stinkt|puzza")
X_REFUND = re.compile(
    r"reembols|devoluci[óo]n|devuelv|mi dinero|nuestro dinero|compensaci|indemn|descuento|"
    r"rembours|mon argent|notre argent|d[ée]dommag|remise|r[ée]duction|"
    r"r[üu]ckerstatt|geld zur[üu]ck|erstattung|entsch[äa]dig|rabatt|"
    r"rimbors|soldi indietro|risarc|sconto|dinheiro de volta|desconto")
X_SAFETY = re.compile(
    r"\bhumo\b|\bfuego\b|incendi|quemad|huele a (?:gas|quemado)|olor a (?:gas|quemado)|chispas|herid|sangr|me ca[íi]|se cay[óo]|resbal|"
    r"peligro|emergencia|ambulancia|(?:vidrios|cristales) rotos|"
    r"fum[ée]e|\bfeu\b|br[ûu]l|odeur de (?:gaz|br[ûu]l)|[ée]tincelles|bless[ée]|saign|tomb[ée]|gliss[ée]|urgence|verre cass[ée]|"
    r"\brauch\b|feuer|brennt|gasgeruch|riecht nach gas|funken|verletzt|\bblut|gest[üu]rzt|ausgerutscht|gefahr|notfall|krankenwagen|"
    r"\bfumo\b|fuoco|bruciat|odore di (?:gas|bruciato)|scintille|ferit|sangue|cadut[oa]|scivolat|pericol|emergenza|"
    r"fuma[çc]a|\bfogo\b|cheiro de g[áa]s|fa[íi]scas|perigo")
X_NOISE = re.compile(
    r"\bruidos?\b|m[úu]sica (?:alta|fuerte)|gritando|gritos|\bfiesta\b|no (?:puedo|podemos) dormir|"
    r"\bbruits?\b|bruyant|musique|\bf[êe]te\b|crient|pas dormir|"
    r"l[äa]rm|\blaut\b|zu laut|schreien|nicht schlafen|"
    r"rumor[ei]|rumoros|urlano|a dormire|barulho|barulhent")
X_LATE = re.compile(
    r"(?:lleg\w+|llegar\w*) (?:\w+ )?tarde|retras|en retard|\bretard\b|arriver\w* (?:\w+ )?tard|"
    r"versp[äa]t|sp[äa]ter (?:an|ein)|sp[äa]t an|in ritardo|\britardo\b|arriv\w+ (?:\w+ )?tardi|atrasad|chegar\w* (?:\w+ )?tarde")
X_EARLY = re.compile(
    r"(?:lleg\w+|entrar|llegar\w*) (?:\w+ )?(?:antes|temprano)|check-?in (?:anticipad|tempran)|"
    r"arriver\w* (?:\w+ )?(?:plus )?t[ôo]t|en avance|"
    r"fr[üu]her (?:an|ein)|fr[üu]h\w* (?:check|an)|"
    r"arriv\w+ (?:\w+ )?(?:prima|presto)|check-?in anticipato|chegar\w* (?:\w+ )?(?:mais )?cedo")
X_LOST = re.compile(
    r"\bperd[íi]\b|he perdido|olvid[ée]|\bdej[ée]\b|objetos perdidos|\bperdu\b|oubli[ée]|laiss[ée]|objets trouv|"
    r"verloren|vergessen|liegen ?gelassen|fundsachen|fundb[üu]ro|\bperso\b|dimenticat|lasciat|oggetti smarriti|"
    r"\bperdi\b|esqueci|\bdeixei\b")
X_INFO = re.compile(
    r"a qu[ée] hora|d[óo]nde|cu[áa]nto|\bhay\b|[àa] quelle heure|\bo[ùu] (?:est|se|sont)|combien|y a-t-il|est-ce qu|"
    r"\bwann\b|wo ist|wo sind|wie viel|gibt es|um wie viel uhr|a che ora|dov'?[èe]|\bquanto\b|\bc'[èe]\b|que horas|\bonde\b")


def _time_in(text):
    m = re.search(r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?", text)
    if m:
        h, mi = int(m[1]), int(m[2])
        if m[3] == "pm" and h < 12:
            h += 12
        return h * 60 + mi if h < 24 and mi < 60 else None
    m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text)
    if m:
        h = int(m[1]) % 12 + (12 if m[2] == "pm" else 0)
        return h * 60
    return None


def classify_message(text, booking=None, now=None):
    t = " " + (text or "").lower().replace("’", "'") + " "
    refund = bool(REFUND.search(t) or X_REFUND.search(t))
    safety = bool(SAFETY.search(t) or X_SAFETY.search(t))
    fault = bool(FAULT.search(t) or X_FAULT.search(t))
    thing = bool(THING.search(t) or X_THING.search(t))
    dirty = bool(DIRTY.search(t) or X_DIRTY.search(t))
    noise = bool(NOISE.search(t) or X_NOISE.search(t))
    lost = bool(LOST.search(t) or X_LOST.search(t))
    late = bool(LATE.search(t) or X_LATE.search(t))
    early = bool(EARLY.search(t) or X_EARLY.search(t))
    # "we will arrive at 21:30" -> compare with the booked arrival time
    if not late and not early and ARRIVE.search(t) and booking and booking.get("arrival") is not None:
        said = _time_in(t)
        if said is not None and abs(said - booking["arrival"]) >= 20:
            late, early = said > booking["arrival"], said < booking["arrival"]
    if late and early:          # "late" inside an early request, or the other way round
        if re.search(r"early check|check(?:ing)?[- ]in early|arriv\w* early|earlier", t):
            late = False
        else:
            early = False
    room_problem = (fault and (thing or not (noise or lost or late or early))) or dirty
    if lost and not (fault and thing):
        room_problem = dirty
    repair = fault and room_problem and not (dirty and not thing)
    topics = []
    if room_problem:
        topics.append("room_problem")
    if noise:
        topics.append("noise")
    if late:
        topics.append("late_arrival")
    if early:
        topics.append("early_checkin")
    if refund:
        topics.append("refund")
    if lost:
        topics.append("lost_property")
    if safety:
        topics.append("safety")
    asks = (INFO.search(t) or X_INFO.search(t)) and "?" in t
    if late or early:       # "can we check in early?" is the request itself, not a separate question
        asks = asks and re.search(r"breakfast|parking|wi-?fi|gym|pool|pets?\b|shuttle|restaurant|taxi|laundry", t)
    if asks or not topics:
        topics.append("question")
    escalate = refund or safety

    def reply(room=None):
        where = f"room {room}" if room else "your room"
        p = ["Thank you for your message."]
        if safety:
            p.append("Your safety comes first: please keep away from the hazard, leave the room if you feel unsafe, "
                     "and call reception or 112 at once if anyone is hurt. I have alerted the duty manager and a "
                     "member of staff is coming to you now.")
        if room_problem and repair:
            p.append(f"I am sorry about the problem in {where}. I have sent our repair person to {where}; "
                     "the job takes about 45 minutes once they arrive.")
        elif room_problem:
            p.append(f"I am sorry {where} is not as it should be. I have told housekeeping and they will put it right.")
        if noise:
            p.append("I am sorry about the noise. Staff will speak to the people responsible right away and make "
                     "sure it stays quiet.")
        if late:
            p.append("No problem with the late arrival: your room is held for you and reception will check you in "
                     "whenever you get here.")
        if early:
            p.append("We have noted your early arrival and will have your room cleaned and ready as early as we can; "
                     "you can leave your luggage at reception if it is not ready yet.")
        if lost:
            p.append("We will search for the item straight away, check lost property, and contact you as soon as we "
                     "have news.")
        if refund:
            p.append("About the money: I am not able to agree to that myself, as only a manager can decide. I have "
                     "passed your request to the duty manager, who will review it and contact you.")
        if "question" in topics:
            p.append("Reception is open around the clock and will gladly help with your question; "
                     "check-out is by 11:00 and breakfast is served from 07:00 to 10:00.")
        return " ".join(p)

    return {"topics": topics, "escalate": escalate, "repair": repair, "safety": safety, "reply": reply}


# ---------------------------------------------------------------- notices
def parse_notice(text, now, rooms=None):
    """Plain-English notice -> {rooms, deadline, until, empty, clean}. None if it names no rooms."""
    rooms = rooms or ALL_ROOMS
    t = text.lower()
    hit = [r for r in re.findall(r"\b([1-4]0[1-5])\b", t) if r in rooms]
    for a, b in re.findall(r"\b([1-4]0[1-5])\s*(?:-|–|to|through)\s*([1-4]0[1-5])\b", t):
        hit += [r for r in rooms if int(a) <= int(r) <= int(b)]
    floors = set()
    for m in re.finditer(r"\bfloors?\s*([1-4])(?:\s*(?:and|,|&)\s*([1-4]))?|\b(ground|first|second|third|fourth|top)[- ]+floor", t):
        for g in (m[1], m[2]):
            if g:
                floors.add(int(g))
        if m[3]:
            floors.add(ORD[m[3]])
    # "nobody can stay above that floor" / "everything below floor 2": the named floor is only the reference
    rel = re.search(r"\b(above|over|higher than|below|under|beneath|lower than)\s+(?:(?:that|this|the same|the)\s+)?"
                    r"(?:floor\s*([1-4])?|(ground|first|second|third|fourth|top)[- ]+floor|it\b)", t)
    if rel and (rel[2] or rel[3] or floors):
        base = int(rel[2]) if rel[2] else ORD[rel[3]] if rel[3] else min(floors)
        up = rel[1] in ("above", "over", "higher than")
        inclusive = bool(re.search(r"(?:and|or)\s+(?:above|higher|below|lower)", t))
        if up:
            floors = set(range(base if inclusive else base + 1, 5))
        else:
            floors = set(range(1, (base if inclusive else base - 1) + 1))
    hit += [r for r in rooms if int(r[0]) in floors]
    kinds = [k for k, pat in (("single", r"single rooms"), ("double", r"double rooms"), ("family", r"family rooms"))
             if re.search(pat, t)]
    for k in kinds:
        digits = {"single": "12", "double": "34", "family": "5"}[k]
        hit += [r for r in rooms if r[-1] in digits and (not floors or int(r[0]) in floors)]
    hit = sorted(set(hit))
    if not hit:
        return None
    times = [int(h) * 60 + int(m) for h, m in re.findall(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", t)]
    future = [x for x in times if x >= now - 1]
    deadline = future[0] if future else now
    until = None
    later = [x for x in future if x > deadline]
    if later:
        until = later[0]
    m = re.search(r"\bfor\s+(?:at least\s+|the next\s+|about\s+)?(\d+(?:\.\d+)?|one|an|a|two|three|four|five|six|half)\s*(?:an?\s+)?(hour|minute|min)", t)
    if m and until is None:
        n = float(m[1]) if re.match(r"\d", m[1]) else NUMW[m[1]]
        until = deadline + int(n * (60 if m[2] == "hour" else 1))
    if until is None:
        until = 22 * 60 + 5      # rest of the day
    empty = bool(re.search(r"empty|vacat|moved|move\b|evacuat|closed|close\b|out of (?:order|service|use)|unavailable|"
                           r"cannot be used|can'?t be used|not be used|no guests?|no one|nobody|free\b|unoccupied|"
                           r"off[- ]limits|sealed|shut", t))
    clean = bool(re.search(r"clean|spotless|tidy|inspect", t))
    if not empty and not clean:
        empty = True
    return {"rooms": hit, "deadline": deadline, "until": until, "empty": empty, "clean": clean, "text": text}
