"""N1 offline checklist only. The official CLI owns packaging and submission."""
def missing_for_review(expected_ids, records):
    from collections import Counter
    records = list(records)
    counts = Counter(task for task, trajectory_present in records)
    expected = set(expected_ids)
    if len(expected) != 100:
        raise ValueError("need the 100 public identifiers")
    return sorted(expected.symmetric_difference(counts) |
                  {task for task,count in counts.items() if count != 1} |
                  {task for task,ok in records if not ok})
