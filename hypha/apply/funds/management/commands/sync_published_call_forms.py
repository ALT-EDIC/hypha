from copy import deepcopy

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from hypha.apply.determinations.models import Determination
from hypha.apply.funds.models.application_revisions import ApplicationRevision
from hypha.apply.funds.models.applications import RoundBase
from hypha.apply.funds.models.submissions import ApplicationSubmission
from hypha.apply.funds.utils import get_copied_form_name
from hypha.apply.review.models import Review
from hypha.apply.stream_forms.blocks import FormFieldBlock
from hypha.apply.utils.blocks import SingleIncludeMixin


FORM_RELATIONS = (
    "forms",
    "review_forms",
    "external_review_forms",
    "determination_forms",
)


def field_identity(field):
    if isinstance(field.block, SingleIncludeMixin):
        return ("named", field.block.name)
    return ("id", field.id)


def answer_key(field, named_answers=False):
    if named_answers and isinstance(field.block, SingleIncludeMixin):
        return field.block.name
    return field.id


def merge_snapshot(old_fields, current_fields, form_data, named_answers=False):
    old_raw = list(old_fields.raw_data)
    current_raw = list(current_fields.raw_data)
    old_items = list(old_fields)
    current_items = list(current_fields)

    if len(old_raw) != len(old_items) or len(current_raw) != len(current_items):
        raise ValueError("StreamField block data could not be paired")

    old_by_identity = {
        field_identity(field): raw for field, raw in zip(old_items, old_raw)
    }
    current_identities = set()
    merged = []
    defaults = {}
    added = 0

    for field, raw in zip(current_items, current_raw):
        identity = field_identity(field)
        current_identities.add(identity)
        merged_raw = deepcopy(raw)
        previous = old_by_identity.get(identity)
        if previous is not None:
            # Named application fields store answers by block name. Keep their old
            # IDs too, so answer lookup remains stable if a block was recreated.
            if identity[0] == "named":
                merged_raw["id"] = previous.get("id")
        else:
            added += 1

        merged.append(merged_raw)
        if previous is None and isinstance(field.block, FormFieldBlock):
            defaults[answer_key(field, named_answers)] = None

    for field, raw in zip(old_items, old_raw):
        if field_identity(field) not in current_identities:
            merged.append(deepcopy(raw))

    new_data = dict(form_data or {})
    for key, value in defaults.items():
        new_data.setdefault(key, value)

    return merged, new_data, added, defaults


def copied_name_matches(source_name, target_name):
    return target_name == source_name or target_name.startswith(
        source_name + " ("
    )


def match_form_links(source_links, target_links):
    matches = []
    issues = []
    used_targets = set()
    processed = set()

    for source in source_links:
        group_key = (getattr(source, "stage", None), source.form.name)
        if group_key in processed:
            continue
        processed.add(group_key)
        source_group = [
            link
            for link in source_links
            if (getattr(link, "stage", None), link.form.name) == group_key
        ]
        target_stage_links = [
            link
            for link in target_links
            if getattr(link, "stage", None) == group_key[0]
            and id(link) not in used_targets
        ]
        target_group = [
            link
            for link in target_stage_links
            if copied_name_matches(group_key[1], link.form.name)
        ]

        if len(target_group) == len(source_group):
            matches.extend(zip(source_group, target_group))
            used_targets.update(id(link) for link in target_group)
            continue

        source_stage_links = [
            link
            for link in source_links
            if getattr(link, "stage", None) == group_key[0]
        ]
        if len(source_stage_links) == 1 and len(target_stage_links) == 1:
            matches.append((source, target_stage_links[0]))
            used_targets.add(id(target_stage_links[0]))
            continue

        issues.append(
            f"could not safely match {group_key[1]!r} in stage "
            f"{group_key[0]!r}; left unmatched forms unchanged"
        )

    for target in target_links:
        if id(target) not in used_targets:
            issues.append(
                f"call form {target.form.name!r} has no matching parent form; "
                "left it unchanged"
            )

    return matches, issues


def stage_index(submission):
    return submission.workflow.stages.index(submission.stage)


def fields_for_stage(links, submission):
    if not links:
        return None
    index = stage_index(submission)
    if index >= len(links):
        index = 0
    return links[index].form.form_fields


def application_fields_for_submission(links, submission):
    stage_number = stage_index(submission) + 1
    candidates = [
        link.form.form_fields
        for link in links
        if getattr(link, "stage", None) == stage_number
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    existing = {field_identity(field) for field in submission.form_fields}
    scores = [
        len(existing.intersection(field_identity(field) for field in candidate))
        for candidate in candidates
    ]
    best = max(scores)
    if best == 0 or scores.count(best) != 1:
        return None
    return candidates[scores.index(best)]


class Command(BaseCommand):
    help = (
        "Sync parent application/evaluation forms to published calls and merge "
        "new fields into existing records without deleting historical fields."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--call-id",
            type=int,
            help="Limit the operation to one published call page ID.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write changes. Without this flag the command only reports a dry run.",
        )

    def handle(self, *args, **options):
        rounds = RoundBase.objects.live()
        if options["call_id"] is not None:
            rounds = rounds.filter(pk=options["call_id"])
        rounds = list(rounds.specific().order_by("path"))

        if options["call_id"] is not None and not rounds:
            raise CommandError(
                f"No published call found with page ID {options['call_id']}."
            )

        if not rounds:
            self.stdout.write("No published calls found.")
            return

        apply_changes = options["apply"]
        mode = "Applying changes" if apply_changes else "Dry run; pass --apply to write"
        self.stdout.write(mode)

        totals = {
            "forms": 0,
            "submissions": 0,
            "revisions": 0,
            "reviews": 0,
            "determinations": 0,
        }
        for call in rounds:
            plan, issues = self.plan_call(call)
            if issues:
                for issue in issues:
                    self.stderr.write(self.style.WARNING(f"Call {call.pk}: {issue}"))

            if not any(plan.values()):
                self.stdout.write(f"Call {call.pk} ({call.title}): no changes.")
                continue

            summary = (
                f"Call {call.pk} ({call.title}): "
                f"{len(plan['forms'])} form definitions, "
                f"{len(plan['submissions'])} submissions, "
                f"{len(plan['revisions'])} revisions, "
                f"{len(plan['reviews'])} reviews, "
                f"{len(plan['determinations'])} determinations"
            )
            self.stdout.write(summary)

            if apply_changes:
                self.apply_plan(plan)

            for key, updates in plan.items():
                totals[key] += len(updates)

        if apply_changes:
            self.stdout.write(
                self.style.SUCCESS(
                    "Updated "
                    + ", ".join(f"{count} {key}" for key, count in totals.items())
                )
            )

    def plan_call(self, call):
        plan = {
            "forms": [],
            "submissions": [],
            "revisions": [],
            "reviews": [],
            "determinations": [],
        }
        issues = []
        parent = call.get_parent()
        if parent is None:
            return plan, ["call has no parent page"]
        parent = parent.specific

        related = {}
        for relation in FORM_RELATIONS:
            source_links = list(
                getattr(parent, relation)
                .select_related("form")
                .order_by("sort_order", "pk")
            )
            target_links = list(
                getattr(call, relation)
                .select_related("form")
                .order_by("sort_order", "pk")
            )
            matches, match_issues = match_form_links(source_links, target_links)
            related[relation] = [source for source, _target in matches]
            issues.extend(f"{relation}: {issue}" for issue in match_issues)

            for source, target in matches:
                source_raw = list(source.form.form_fields.raw_data)
                target_raw = list(target.form.form_fields.raw_data)
                target_name = target.form.name
                if not copied_name_matches(source.form.name, target_name):
                    target_name = get_copied_form_name(source.form.name)
                if source_raw != target_raw or target_name != target.form.name:
                    plan["forms"].append(
                        (target.form, target_name, source_raw)
                    )

        if related["forms"]:
            submissions = ApplicationSubmission.objects.filter(
                round_id=call.pk
            ).select_related("round", "page")
            for submission in submissions:
                current_fields = application_fields_for_submission(
                    related["forms"], submission
                )
                if current_fields is None:
                    issues.append(
                        f"submission {submission.pk}: could not uniquely match its "
                        "application form; left its snapshot unchanged"
                    )
                    continue
                try:
                    update = self.snapshot_update(
                        submission,
                        current_fields,
                        named_answers=True,
                    )
                except ValueError as error:
                    issues.append(f"submission {submission.pk}: {error}")
                    continue
                if update:
                    plan["submissions"].append((submission.pk, update))
                    revisions = ApplicationRevision.objects.filter(
                        submission_id=submission.pk
                    )
                    for revision_id, revision_data in revisions.values_list(
                        "pk", "form_data"
                    ):
                        merged_data = dict(revision_data or {})
                        for key in update["added_data"]:
                            merged_data.setdefault(key, None)
                        if merged_data != revision_data:
                            plan["revisions"].append((revision_id, merged_data))

        if related["review_forms"] or related["external_review_forms"]:
            reviews = Review.objects.filter(
                submission__round_id=call.pk
            ).select_related("submission", "author__reviewer")
            for review in reviews:
                links = related["review_forms"]
                external_links = related["external_review_forms"]
                if (
                    review.submission.stage.has_external_review
                    and not external_links
                    and not review.author.reviewer.is_apply_staff
                ):
                    issues.append(
                        f"review {review.pk}: external review forms differ from "
                        "their parent; left its snapshot unchanged"
                    )
                    continue
                if (
                    review.submission.stage.has_external_review
                    and external_links
                    and not review.author.reviewer.is_apply_staff
                ):
                    links = external_links
                current_fields = fields_for_stage(links, review.submission)
                if current_fields is None:
                    issues.append(
                        f"review {review.pk}: no matching review form; left its "
                        "snapshot unchanged"
                    )
                    continue
                update = self.snapshot_update(review, current_fields)
                if update:
                    plan["reviews"].append((review.pk, update))

        if related["determination_forms"]:
            determinations = Determination.objects.filter(
                submission__round_id=call.pk
            ).select_related("submission")
            for determination in determinations:
                if determination.data is not None:
                    continue
                current_fields = fields_for_stage(
                    related["determination_forms"], determination.submission
                )
                if current_fields is None:
                    continue
                update = self.snapshot_update(determination, current_fields)
                if update:
                    plan["determinations"].append((determination.pk, update))

        return plan, issues

    @staticmethod
    def snapshot_update(record, current_fields, named_answers=False):
        merged_fields, merged_data, _added, added_data = merge_snapshot(
            record.form_fields,
            current_fields,
            record.form_data,
            named_answers=named_answers,
        )
        existing_fields = list(record.form_fields.raw_data)
        if merged_fields == existing_fields and merged_data == record.form_data:
            return None
        return {
            "form_fields": merged_fields,
            "form_data": merged_data,
            "added_data": added_data,
        }

    @staticmethod
    def apply_plan(plan):
        with transaction.atomic():
            for form, name, form_fields in plan["forms"]:
                update_fields = []
                if form.name != name:
                    form.name = name
                    update_fields.append("name")
                if list(form.form_fields.raw_data) != form_fields:
                    form.form_fields = form_fields
                    update_fields.append("form_fields")
                if update_fields:
                    form.save(update_fields=update_fields)

            for key in ("submissions", "reviews", "determinations"):
                model = {
                    "submissions": ApplicationSubmission,
                    "reviews": Review,
                    "determinations": Determination,
                }[key]
                for pk, update in plan[key]:
                    model_update = {
                        name: value
                        for name, value in update.items()
                        if name != "added_data"
                    }
                    model.objects.filter(pk=pk).update(**model_update)

            for revision_id, form_data in plan["revisions"]:
                ApplicationRevision.objects.filter(pk=revision_id).update(
                    form_data=form_data
                )
