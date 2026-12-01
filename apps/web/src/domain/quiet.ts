import { whenText } from "./time";

export const quietFirst = <T extends { quiet?: string }>(rows: T[]): T[] => [...rows.filter((row) => row.quiet !== undefined), ...rows.filter((row) => row.quiet === undefined)];

export const quietBanner = (name: string): string => "No answer from " + name + " for 1 hour";

export const quietText = (name: string, since: string, now: number): string => quietBanner(name) + " (since " + whenText(since, now) + " ET). Check " + name + "'s setup.";

export const quietTitle = (name: string): string => "● No answer from " + name + " · Quarterdeck";
