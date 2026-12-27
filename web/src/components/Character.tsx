import { POSE_ROW, type AssignedCharacter, type CharacterPose } from "../characters";

interface CharacterProps {
  readonly character: AssignedCharacter;
  readonly pose: CharacterPose;
  readonly size: 32 | 64;
  readonly className?: string;
}

export function Character({ character, pose, size, className }: CharacterProps) {
  const classes = [
    "character-sprite",
    size === 64 ? "character-64" : "character-32",
    pose === "working" ? "character-working" : "",
    className ?? "",
  ]
    .filter(Boolean)
    .join(" ");

  if (!character.sheetUrl) {
    return (
      <span
        className={`${classes} character-initial`}
        aria-hidden="true"
        style={{ width: `${size}px`, height: `${size}px` }}
      >
        {character.initial}
      </span>
    );
  }

  const row = POSE_ROW[pose];
  const bgW = size * 6;
  const bgH = size * 4;
  const posX = -(character.column * size);
  const posY = -(row * size);

  return (
    <span
      className={classes}
      aria-hidden="true"
      style={{
        width: `${size}px`,
        height: `${size}px`,
        backgroundImage: `url("${character.sheetUrl}")`,
        backgroundSize: `${bgW}px ${bgH}px`,
        backgroundPosition: `${posX}px ${posY}px`,
        imageRendering: "pixelated",
      }}
    />
  );
}
