// Answer time questions from the device clock, not the model.
// Place data in places.json comes from GeoNames (geonames.org), CC BY 4.0.
import data from './places.json';

// [name, country code, state code, time zone number, population in thousands]
type City = [string, string, string, number, number];
const CITIES = data.cities as unknown as City[];
const ZONES = data.zones as string[];
const COUNTRIES = data.countries as Record<string, string>;
const STATES = data.states as Record<string, string>;

// A name used in more than one country goes to this country first.
const HOME = 'ZA';

// Other names people say, pointing at the name used in the data.
const COUNTRY_ALIASES: Record<string, string> = {
  'usa': 'US', 'us': 'US', 'america': 'US', 'united states of america': 'US',
  'uk': 'GB', 'britain': 'GB', 'great britain': 'GB', 'uae': 'AE',
};
const CITY_ALIASES: [string, string, string][] = [
  // said, name in the data, country
  ['newcastle', 'Newcastle upon Tyne', 'GB'],
  ['new york', 'New York City', 'US'],
  ['port elizabeth', 'Gqeberha', 'ZA'],
  ['bombay', 'Mumbai', 'IN'],
  ['bangalore', 'Bengaluru', 'IN'],
  ['calcutta', 'Kolkata', 'IN'],
  ['madras', 'Chennai', 'IN'],
];

function norm(text: string): string {
  return text
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '') // remove accents
    .toLowerCase()
    .replace(/['\u2019]/g, '')
    .replace(/[^a-z]+/g, ' ')
    .trim()
    .replace(/\bsaint\b/g, 'st');
}

function add<T>(map: Map<string, T[]>, key: string, value: T) {
  const list = map.get(key);
  if (list) list.push(value);
  else map.set(key, [value]);
}

function buildIndex() {
  const cities = new Map<string, City[]>(); // each list is biggest first
  const states = new Map<string, string[]>();
  const countries = new Map<string, string>();
  for (const city of CITIES) add(cities, norm(city[0]), city);
  for (const [said, name, cc] of CITY_ALIASES) {
    const city = CITIES.find((c) => c[0] === name && c[1] === cc);
    if (city) add(cities, said, city);
  }
  for (const [code, name] of Object.entries(STATES)) add(states, norm(name), code);
  for (const [code, name] of Object.entries(COUNTRIES)) countries.set(norm(name), code);
  for (const [said, code] of Object.entries(COUNTRY_ALIASES)) countries.set(said, code);
  return { cities, states, countries };
}

let cache: ReturnType<typeof buildIndex> | undefined;
const index = () => (cache ??= buildIndex());

type Place =
  | { label: string; zone: string }
  | { label: string; area: City[] }; // a whole country or state

const join = (...parts: (string | undefined)[]) =>
  [...new Set(parts.filter(Boolean))].join(', ');

const stateOf = (city: City) => STATES[`${city[1]}.${city[2]}`];

function cityPlace(list: City[]): Place | undefined {
  const city = [...list].sort(
    (a, b) => Number(b[1] === HOME) - Number(a[1] === HOME) || b[4] - a[4],
  )[0];
  if (!city) return undefined;
  return { label: join(city[0], stateOf(city), COUNTRIES[city[1]]), zone: ZONES[city[3]] };
}

function countryPlace(code: string): Place {
  return { label: COUNTRIES[code], area: CITIES.filter((c) => c[1] === code) };
}

function statePlace(codes: string[]): Place | undefined {
  const code = codes.find((c) => c.startsWith(`${HOME}.`)) ?? codes[0];
  if (!code) return undefined;
  const [cc, state] = code.split('.');
  return {
    label: join(STATES[code], COUNTRIES[cc]),
    area: CITIES.filter((c) => c[1] === cc && c[2] === state),
  };
}

/** Read "England", "Texas" or "New South Wales Australia" after a place name. */
function qualifier(rest: string): { cc?: string; states?: string[] } | undefined {
  const { states, countries } = index();
  const words = rest.split(' ');
  for (let i = 0; i <= words.length; i++) {
    const stateText = words.slice(0, i).join(' ');
    const countryText = words.slice(i).join(' ');
    const cc = countryText ? countries.get(countryText) : undefined;
    const inStates = stateText ? states.get(stateText) : undefined;
    if ((countryText && !cc) || (stateText && !inStates)) continue;
    return { cc, states: inStates };
  }
  return undefined;
}

/** Find "city", "state", "country", or a name followed by its state or country. */
function findPlace(said: string): Place | undefined {
  const { cities, states, countries } = index();
  const text = said.replace(/^the /, '');
  const country = countries.get(text);
  if (country) return countryPlace(country);
  const whole = cityPlace(cities.get(text) ?? []) ?? statePlace(states.get(text) ?? []);
  if (whole) return whole;

  const words = text.split(' ');
  for (let i = words.length - 1; i > 0; i--) {
    const name = words.slice(0, i).join(' ');
    const rest = words.slice(i).join(' ').replace(/^in /, '').replace(/^the /, '');
    const where = qualifier(rest);
    if (!where) continue;
    const fits = (cc: string, state: string) =>
      (!where.cc || where.cc === cc) && (!where.states || where.states.includes(`${cc}.${state}`));
    const found =
      cityPlace((cities.get(name) ?? []).filter((c) => fits(c[1], c[2]))) ??
      statePlace((states.get(name) ?? []).filter((code) => fits(...(code.split('.') as [string, string]))));
    if (found) return found;
  }
  return undefined;
}

const NAME = '(?:(?:hey |hi |hello )?(?:ultron|ultra|ultran|ultram|altron|ul tron|all tron) )?';
const ASK =
  '(?:what time is it|what is the time|whats the time|what s the time|' +
  '(?:can you |could you )?(?:please )?tell me the time|do you have the time|' +
  'what is the current time|whats the current time|the time|time)';
const PLACE = '(?: (?:right now |now )?in ([a-z ]+?))?';
const TAIL = '(?: (?:right now|now|please|sir|ultron))*';
const TIME = new RegExp(`^${NAME}(?:please )?${ASK}${PLACE}${TAIL}$`);

/** Returns null when the message is not a time question Ultron can answer. */
function parse(text: string): { place?: Place } | null {
  const found = norm(text).match(TIME);
  if (!found) return null;
  if (!found[1]) return {};
  const place = findPlace(found[1]);
  return place ? { place } : null;
}

export function isTimeQuestion(text: string): boolean {
  return parse(text) !== null;
}

function clockTime(now: Date, timeZone?: string): string {
  return new Intl.DateTimeFormat('en-US', {
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
    timeZone, // undefined means this device's own time zone
  }).format(now).replace(/\u202f/g, ' ');
}

/** The time most of an area shows, or null if it is really split. */
function areaTime(area: City[], now: Date): string | null {
  const people = new Map<string, number>();
  let total = 0;
  for (const city of area) {
    const time = clockTime(now, ZONES[city[3]]);
    people.set(time, (people.get(time) ?? 0) + city[4] + 1);
    total += city[4] + 1;
  }
  const [time, count] = [...people].sort((a, b) => b[1] - a[1])[0] ?? ['', 0];
  return total && count / total >= 0.9 ? time : null;
}

export function timeReply(text: string, now: Date = new Date()): string {
  const place = parse(text)?.place;
  if (!place) return `It is ${clockTime(now)}, Mr. Singh.`;
  const time = 'zone' in place ? clockTime(now, place.zone) : areaTime(place.area, now);
  return time
    ? `In ${place.label} it is ${time}, Mr. Singh.`
    : `${place.label} has more than one time zone, Mr. Singh. Please name a city.`;
}
