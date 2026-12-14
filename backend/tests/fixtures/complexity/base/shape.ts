export function area(kind: string, a: number): number {
  return a * a;
}

export function label(kind: string): string {
  return kind ? kind : "none";
}
