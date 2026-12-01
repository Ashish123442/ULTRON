// Answer time questions from the device clock, not the model.

// Add a place here as 'name in lower case': ['Spoken name', 'Time zone'].
const PLACES: Record<string, [string, string]> = {
  'london': ['London', 'Europe/London'],
  'paris': ['Paris', 'Europe/Paris'],
  'berlin': ['Berlin', 'Europe/Berlin'],
  'moscow': ['Moscow', 'Europe/Moscow'],
  'cairo': ['Cairo', 'Africa/Cairo'],
  'nairobi': ['Nairobi', 'Africa/Nairobi'],
  'johannesburg': ['Johannesburg', 'Africa/Johannesburg'],
  'south africa': ['South Africa', 'Africa/Johannesburg'],
  'dubai': ['Dubai', 'Asia/Dubai'],
  'mumbai': ['Mumbai', 'Asia/Kolkata'],
  'delhi': ['Delhi', 'Asia/Kolkata'],
  'india': ['India', 'Asia/Kolkata'],
  'singapore': ['Singapore', 'Asia/Singapore'],
  'hong kong': ['Hong Kong', 'Asia/Hong_Kong'],
  'beijing': ['Beijing', 'Asia/Shanghai'],
  'china': ['China', 'Asia/Shanghai'],
  'tokyo': ['Tokyo', 'Asia/Tokyo'],
  'japan': ['Japan', 'Asia/Tokyo'],
  'sydney': ['Sydney', 'Australia/Sydney'],
  'new york': ['New York', 'America/New_York'],
  'chicago': ['Chicago', 'America/Chicago'],
  'los angeles': ['Los Angeles', 'America/Los_Angeles'],
};

const NAME = '(?:(?:hey |hi |hello )?(?:ultron|ultra|ultran|ultram|altron|ul tron|all tron) )?';
const ASK =
  '(?:what time is it|what is the time|whats the time|what s the time|' +
  '(?:can you |could you )?(?:please )?tell me the time|do you have the time|' +
  'what is the current time|whats the current time|the time|time)';
const PLACE = `(?: (?:right now |now )?in (${Object.keys(PLACES).join('|')}))?`;
const TAIL = '(?: (?:right now|now|please|sir|ultron))*';
const TIME = new RegExp(`^${NAME}(?:please )?${ASK}${PLACE}${TAIL}$`);

function match(text: string): RegExpMatchArray | null {
  const plain = text.toLowerCase().replace(/['\u2019]/g, '').replace(/[^a-z]+/g, ' ').trim();
  return plain.match(TIME);
}

/** True only when the whole message asks for the time here or in a listed place. */
export function isTimeQuestion(text: string): boolean {
  return match(text) !== null;
}

export function timeReply(text: string, now: Date = new Date()): string {
  const key = match(text)?.[1];
  const place = key ? PLACES[key] : undefined;
  const time = new Intl.DateTimeFormat('en-US', {
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
    timeZone: place?.[1], // undefined means this device's own time zone
  }).format(now).replace(/\u202f/g, ' ');
  return place ? `In ${place[0]} it is ${time}, Mr. Singh.` : `It is ${time}, Mr. Singh.`;
}
