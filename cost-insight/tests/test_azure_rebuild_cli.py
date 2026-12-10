"""Real CLI and coordinator, with only the external namespace API replaced."""
import json

from cost_insight.jobs import azure_utilization_rebuild, cli
from test_azure_utilization_rebuild import API, config


def test_parent_cli_has_no_database_client_or_secret_requirement(monkeypatch,tmp_path,capsys):
    class CompletedAPI(API):
        def create_job(self,manifest):
            result=super().create_job(manifest)
            if result:self.finish(manifest['metadata']['name'])
            return result
    api=CompletedAPI()
    monkeypatch.setattr(azure_utilization_rebuild,'KubernetesAPI',lambda:api)
    def forbidden_database(*args,**kwargs):raise AssertionError('parent must not build a DB client')
    monkeypatch.setattr(cli,'build_engine',forbidden_database)
    path=tmp_path/'run.json';path.write_text(json.dumps(config()))
    assert cli.main(['rebuild-azure-utilization','--run-config',str(path)])==0
    result=json.loads(capsys.readouterr().out)
    assert result['state']=='completed' and result['percent']==100 and result['completed_days']==2
    assert result['missing_tasks']==2 and result['cpu_measured']==10 and result['memory_measured']==8
    assert len(api.created)==7 and result['collector_paused'] is True
