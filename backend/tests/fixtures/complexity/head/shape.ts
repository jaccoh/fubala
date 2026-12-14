export function area(kind: string, a: number): number {
  if (kind === "square") {
    return a * a;
  }
  if (kind === "circle" || kind === "disc") {
    return 3.14 * a * a;
  }
  if (kind === "triangle" && a > 0) {
    return (a * a) / 2;
  }
  for (let i = 0; i < a; i++) {
    if (i > 100) {
      return i;
    }
  }
  return 0;
}

export function label(kind: string): string {
  return kind ? kind : "none";
}
