# Federation

What TCF is, its principles, goals, scope, history, and how to change the rules.

## About TCF

TCF is a group of independent Telegram groups formed around a shared interest in Transsion devices. Its purpose is learning, sharing, and building a safe and orderly community.

Each group still governs itself. These rules are only a shared minimum standard, not an official organization or a legal entity.

These rules replace the older code of conduct that had no definitions, division of duties, or clear enforcement process.

## Terms

- **TCF**: a group of independent Telegram groups that agree to use these rules. Its members are groups, not people. It is not an official organization or a legal entity.
- **Member group**: a Telegram group that meets all three conditions:

  1. its admins state their approval and it is recorded in the admin coordination group or the official TCF channel;
  2. the group is listed in the member list on the official TCF channel; and
  3. that approval has not been withdrawn.

- **Federation Admin**: an admin of a member group who handles coordination between groups, the member list, and the federation block list. They do not manage the internal affairs of other groups.
- **Administrator**: a member appointed by a group's admin to manage membership and the group's technical side.
- **Moderator**: a member appointed by a group's admin to watch the conversation and remove content. They cannot issue sanctions unless a written decision says otherwise.
- **Manager**: an Administrator or a Moderator.
- **Community Platform**: member groups, the official TCF channel, and the admin coordination group. These rules apply nowhere else.
- **Member**: a person who joined at least one member group. Membership attaches to the group, not to TCF.
- **Developer**: a member who creates, develops, maintains, or releases a Work.
- **Work**: software, a ROM, a kernel, a module, an app, a theme, documentation, a guide, writing, visual work, or another development output.
- **Violation**: conduct that meets the elements of a prohibition and is proven according to the enforcement process. Criticism or a difference of opinion is not a violation, unless the way it is expressed is.
- **Immediate moderation action**: a temporary safeguard such as removing content, a timed mute, or restricting links. It is not a sanction.
- **Sanction**: an action after review, such as a reprimand, warning, mute, removal, federation block, or removal of authority.
- **Moderation decision**: a written decision containing the identity, the rule broken, the evidence, the severity, the sanction, and how to appeal.
- **Appeal**: a request for re-examination by the sanctioned party, addressed to a different body.
- **Conflict of interest**: a Manager reviewing a case is the reporter, the harmed party, the party under review, or has a questionable personal relationship with them.
- **Day**: a calendar day.
- **Evidence**: a message, screenshot, link, file, log, witness statement, or document that can be re-examined.

## Enforcement principles

1. Written: prohibitions and sanctions must be written down first.
2. Equal: every member and manager is treated the same.
3. Proportionate: the sanction matches the severity and impact.
4. Accountable: decisions rest on written evidence.
5. Impartial: the reviewer is free of conflicts of interest.
6. Privacy: personal data is used only as needed for federation moderation. Bot data handling is described in the Doxing and Privacy rules.
7. Free expression: criticism and questions are allowed as long as they do not violate the rules.
8. Group autonomy: each group stays independent; these rules are only a minimum standard.

## Goals

1. Certainty about prohibitions and their consequences.
2. Protection of members from illegal content, privacy violations, fraud, and abuse of authority.
3. Enforcement that is fair and can be reviewed again.
4. Keeping groups a safe place to learn.

## Scope

1. Applies in member groups, the official channel, and the admin coordination group.
2. Also applies outside the groups when someone uses the TCF name or logo without the right, discloses Personal Information or Testing material, or continues conduct started in a group.
3. Ordinary private conversation is not covered.
4. Additional group rules apply only if they are written, announced, do not conflict, create no new sanctions, and are accessible to members.
5. If they conflict, these rules prevail.
6. A group's admin can withdraw its group at any time through a statement in the coordination group. It takes effect when recorded, is not retroactive, and does not stop cases already running.
7. Federation bans and mutes issued by federation staff apply across groups: each is recorded once and applied to every connected group. Kicks and warnings apply in the group where the command ran. A warning that reaches the limit triggers an automatic federation ban; cross-group warnings can also trigger one when the federation limit is enabled. There is no separate "group ban" apart from the federation ban.

## Key rules

1. No sanction without a written rule. Verbal instructions or custom cannot be the basis.
2. When in doubt, choose the reading that favors the party under review.
3. One act falls under one rule only, the most specific one. Nobody is punished twice.

## Enforcement through the bot

The federation bot carries out actions with different reach:

- **Federation ban** (`/tcban`, `/tcunban`): one decision applies in every connected group and the main group, with mandatory proof and a path to appeal.
- **Federation mute** (`/tcmute`, `/tcunmute`): a message restriction in every connected group and the main group, permanent or timed.
- **Kick** (`/tckick`): removes the target from the group where the command ran only. It does not lift a federation ban or mute.
- **Warn** (`/tcwarn`): warnings are recorded per group. When the count reaches the group limit, the bot issues an automatic federation ban; warnings in that group then stop counting toward the limit, but the history stays stored. `/tcunwarn` removes one, `/warns` lists them, and `/resetwarns` clears them.

An action that fails to reach one group stays queued and is retried until it succeeds or its attempts run out. One failed group does not cancel the action in the others.

A banned member can appeal: with `#appeal` in the main group, or through the appeal link on the ban card sent in direct messages. The appeal is recorded and reviewed, and the outcome is written on the decision.

## Lists kept by Federation Admins

- The member group list, the manager list, and the federation block list, kept on the official TCF channel and in the admin coordination group.
- The member group list also records official transaction spaces.
- Every change is recorded with its date and the group name.
- Poll results in the coordination group are evaluation input only; they do not change the rules yet.

## Changing the rules

1. A proposal with its full text is announced in the coordination group and the official channel.
2. Each member group has one vote, delivered by the group's admin or a person they appoint.
3. Voting stays open for at least 7 days.
4. A proposal passes when more than half of the votes cast agree, and at least half of all member groups voted.
5. The result is recorded and announced on the official channel.
6. A group that disagrees may leave TCF without being considered in violation.
7. Changes that add prohibitions or make sanctions heavier apply no earlier than 7 days after announcement and are not retroactive. Changes that lighten them apply to cases that are not final yet.

## Entry into force

1. In force from the moment the group is listed and the rules are announced on the official channel and available in the group.
2. Sanctions apply only to conduct after 7 days from the announcement in that group.
3. Immediate moderation actions remain possible from the day of the announcement.
4. In force without a time limit until changed or withdrawn.
5. A group leaving TCF does not erase sanctions that are already final or the duty of confidentiality.

## Notes

- TCF is not a legal entity, so it has no official organizational structure.
- A group may have additional rules as long as they do not conflict with these.
- Immediate moderation actions are safeguards; sanctions are penalties. Their procedure differs.
