"""Read-only historical daily-visitor evaluation, separate from room history."""
from pathlib import Path
import csv
import io
import json


def report():
    return json.loads(Path(__file__).with_name('static').joinpath('restaurant_benchmark.json').read_text())


def export_csv():
    data = report()
    output = io.StringIO(newline='')
    fields = ('restaurant_id', 'issue_date', 'visit_date', 'lead_day', 'actual',
              'sarimax', 'same_weekday_last_week', 'last_observed_value',
              'sarimax_error', 'common')
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for point in data['points']:
        writer.writerow({key: data['restaurant_id'] if key == 'restaurant_id' else point[key] for key in fields})
    return output.getvalue().encode('utf-8')
