/**
 * The backend's OS, from `/api/system` `platform` ("Linux <kernel>", "Darwin <release>" or
 * "Windows 11 23H2 (build ...)"). Unknown (not loaded yet) counts as neither Mac nor Windows,
 * which keeps the Linux texts until it is known.
 */
import type { SystemInfo } from '$lib/types/index.js';

type Platformed = Pick<SystemInfo, 'platform'> | null | undefined;

export const onMac = (system: Platformed): boolean => !!system?.platform.startsWith('Darwin');

export const onWindows = (system: Platformed): boolean => !!system?.platform.startsWith('Windows');

/** The desktop's calendars: GNOME Online Accounts on Linux, classic Outlook on Windows. Not on the Mac. */
export const desktopCalendarHere = (system: Platformed): boolean => !onMac(system);
