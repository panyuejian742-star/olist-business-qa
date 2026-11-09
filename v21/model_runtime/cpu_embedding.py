"""CPU embedding lookup: move selected vectors, never the full vocabulary."""
import torch


class CPUResidentEmbedding(torch.nn.Module):
    def __init__(self, embedding):
        super().__init__()
        if embedding.weight.device.type != 'cpu':
            raise ValueError('Embedding weights must already be materialized on CPU')
        self.embedding = embedding

    @property
    def weight(self):
        return self.embedding.weight

    def forward(self, input_ids):
        output = self.embedding(input_ids.to('cpu'))
        return output.to(input_ids.device)
