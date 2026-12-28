from collections import Counter
from networkx.classes.digraph import DiGraph
from typing import Any,List
from maze.core.workflow.task import CodeTask
from typing import Dict
import networkx as nx
import time

from maze.utils.resource_infer import infer_task_signals

from maze.core.scheduler.strategy import DEFAULT_PREDICTED_DURATION_SECONDS

HACS_TASK_TYPE_AVG_TIMES = dict(DEFAULT_PREDICTED_DURATION_SECONDS)


def _uses_local_generation(code: str) -> bool:
    return infer_task_signals(code)["generation"]


class Workflow:
    def __init__(self, id: str):
        self.id: str = id
        self.graph: DiGraph[Any] = nx.DiGraph()
        self.tasks: Dict[str, CodeTask] = {}
        self.remaining_task_num: int = 0
        self.graph.graph["total_gpu_tasks"] = 0
        self.graph.graph["remaining_gpu_tasks"] = 0

    def add_task(self, task_id: str, task: CodeTask) -> None:
        """
        Add a task to workflow
        """
        if task_id != task.task_id:
            raise ValueError("task_id must match task.task_id")
        self.tasks[task_id] = task
        self.graph.add_node(task_id)
        self.remaining_task_num += 1

    def add_edge(self, source_task_id: str, target_task_id: str) -> None:
        """
        Add a edge to workflow (dependency: source -> target)
        """
        if source_task_id not in self.graph or target_task_id not in self.graph:
            raise ValueError("Both tasks must exist in the workflow before adding an edge.")
        self.graph.add_edge(source_task_id, target_task_id)
        if not nx.is_directed_acyclic_graph(self.graph):
            self.graph.remove_edge(source_task_id, target_task_id)
            raise ValueError("The edge would make the workflow contain a cycle.")
       
    def get_start_task(self) -> List[CodeTask]:
        """
        Get start tasks from workflow (tasks with no incoming edges)
        """
        start_nodes = [node for node in self.graph.nodes if self.graph.in_degree(node) == 0]
        return [self.tasks[node] for node in start_nodes]

    def get_total_task_num(self) -> int:
        """
        Get total task number in workflow
        """
        return self.graph.number_of_nodes()

    def _get_task_type(self, task_id: str) -> str:
        task = self.tasks[task_id]
        return getattr(task, "task_kind", "cpu") or "cpu"

    def mark_task_started(self, task_id: str) -> None:
        task = self.tasks.get(task_id)
        if task is not None:
            task.mark_started()

    def prepare_for_strategy(self, strategy: str) -> None:
        if strategy != "HACS":
            return

        total_gpu_tasks = 0
        total_value_tasks = 0
        for node in self.graph.nodes:
            task_type = self._get_task_type(node)
            is_value_task = self.tasks[node].is_inference()
            self.graph.nodes[node]["is_value_task"] = is_value_task
            self.graph.nodes[node]["task_type"] = task_type
            self.graph.nodes[node]["task_kind"] = task_type
            self.graph.nodes[node]["pred_time"] = HACS_TASK_TYPE_AVG_TIMES[task_type]
            self.graph.nodes[node]["predicted_duration"] = HACS_TASK_TYPE_AVG_TIMES[task_type]
            self.graph.nodes[node]["prediction_source"] = "task_kind_default"
            if task_type == "gpu":
                total_gpu_tasks += 1
            if is_value_task:
                total_value_tasks += 1

        self.graph.graph["total_gpu_tasks"] = total_gpu_tasks
        self.graph.graph["remaining_gpu_tasks"] = total_gpu_tasks
        self.graph.graph["total_value_tasks"] = total_value_tasks
        self.graph.graph["remaining_value_tasks"] = total_value_tasks

        topo_order = list(nx.topological_sort(self.graph))
        for node in topo_order:
            predecessors = list(self.graph.predecessors(node))
            if not predecessors:
                self.graph.nodes[node]["n_anc"] = 0
            else:
                self.graph.nodes[node]["n_anc"] = (
                    max(self.graph.nodes[pred].get("n_anc", 0) for pred in predecessors) + 1
                )

        # Inference depth counts calls on a single path, including this node.
        # Every unfinished inference has an unfinished suffix at every lower
        # depth, so the occupied levels are always contiguous from 1.
        self._pending_by_depth = Counter()
        for node in reversed(topo_order):
            successors = list(self.graph.successors(node))
            info = self.graph.nodes[node]
            depth = int(info["is_value_task"]) + max(
                (self.graph.nodes[child]["inference_depth"] for child in successors),
                default=0,
            )
            info["inference_depth"] = depth
            if info["is_value_task"]:
                self._pending_by_depth[depth] += 1
            if not successors:
                self.graph.nodes[node]["n_desc"] = 0
            else:
                self.graph.nodes[node]["n_desc"] = (
                    max(self.graph.nodes[succ].get("n_desc", 0) for succ in successors) + 1
                )
        self.graph.graph["inference_widths"] = dict(self._pending_by_depth)
        self.graph.graph["remaining_inference_depth"] = len(self._pending_by_depth)

    def finish_task(self, task_id: str, strategy: str) -> List[CodeTask]:
        """
        Finish a task in workflow and return next ready tasks.
        A task is ready if all its predecessors are finished.
        """
        if task_id not in self.tasks:
            raise ValueError(f"Task {task_id} not found in workflow.")
        
        task = self.tasks[task_id]
        if task.completed:
            return []
        self.remaining_task_num -= 1
        task.completed = True
        task.finish_time = time.time()

        if strategy == "HACS" and self.graph.nodes[task_id].get("task_type") == "gpu":
            remaining_gpu_tasks = self.graph.graph.get("remaining_gpu_tasks", 0)
            if remaining_gpu_tasks > 0:
                self.graph.graph["remaining_gpu_tasks"] = remaining_gpu_tasks - 1
        if strategy == "HACS" and self.graph.nodes[task_id].get("is_value_task"):
            depth = self.graph.nodes[task_id]["inference_depth"]
            self._pending_by_depth[depth] -= 1
            if self._pending_by_depth[depth] == 0:
                del self._pending_by_depth[depth]
                self.graph.graph["remaining_inference_depth"] = len(self._pending_by_depth)
            remaining_value_tasks = self.graph.graph.get("remaining_value_tasks", 0)
            if remaining_value_tasks > 0:
                self.graph.graph["remaining_value_tasks"] = remaining_value_tasks - 1

        ready_tasks = []
        for successor in self.graph.successors(task_id):
            # Check if all predecessors are completed
            pred_tasks = [self.tasks[p] for p in self.graph.predecessors(successor)]
            if all(pred.completed  for pred in pred_tasks): 
                ready_tasks.append(self.tasks[successor])
        
        return ready_tasks

    
